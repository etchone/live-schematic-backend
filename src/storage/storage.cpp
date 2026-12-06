#include "storage/storage.hpp"

#include <algorithm>
#include <charconv>
#include <iostream>
#include <map>
#include <set>
#include <stdexcept>

namespace live_schematic {
namespace {

using nlohmann::json;
using Id = sqlite3_int64;

void check(sqlite3* db, int code, int expected = SQLITE_OK) {
    if (code != expected) {
        throw std::runtime_error(std::string("SQLite: ") + sqlite3_errmsg(db));
    }
}

void sql(sqlite3* db, const char* text) {
    check(db, sqlite3_exec(db, text, nullptr, nullptr, nullptr));
}

class Transaction {
public:
    Transaction(sqlite3* db, const char* begin) : db_(db) { sql(db_, begin); }
    ~Transaction() { if (db_) sqlite3_exec(db_, "ROLLBACK", nullptr, nullptr, nullptr); }
    void commit() { sql(db_, "COMMIT"); db_ = nullptr; }
    Transaction(const Transaction&) = delete;
    Transaction& operator=(const Transaction&) = delete;

private:
    sqlite3* db_;
};

class Statement {
public:
    Statement(sqlite3* db, const char* text) : db_(db) {
        check(db, sqlite3_prepare_v2(db, text, -1, &stmt_, nullptr));
    }
    ~Statement() { sqlite3_finalize(stmt_); }
    Statement(const Statement&) = delete;
    Statement& operator=(const Statement&) = delete;

    template<class... Args>
    void bind(const Args&... args) {
        check(db_, sqlite3_reset(stmt_));
        check(db_, sqlite3_clear_bindings(stmt_));
        int index = 0;
        (bind_one(++index, args), ...);
    }

    template<class... Args>
    Id insert(const Args&... args) {
        bind(args...);
        check(db_, sqlite3_step(stmt_), SQLITE_DONE);
        return sqlite3_last_insert_rowid(db_);
    }

    bool next() {
        const auto code = sqlite3_step(stmt_);
        if (code == SQLITE_DONE) return false;
        check(db_, code, SQLITE_ROW);
        return true;
    }

    Id number(int column) const { return sqlite3_column_int64(stmt_, column); }
    json nullable_number(int column) const {
        return sqlite3_column_type(stmt_, column) == SQLITE_NULL ? json(nullptr) : json(number(column));
    }
    std::string text(int column) const {
        const auto* data = sqlite3_column_text(stmt_, column);
        if (!data) return {};
        return {reinterpret_cast<const char*>(data), static_cast<std::size_t>(sqlite3_column_bytes(stmt_, column))};
    }
    json nullable_text(int column) const {
        return sqlite3_column_type(stmt_, column) == SQLITE_NULL ? json(nullptr) : json(text(column));
    }

private:
    void bind_one(int index, Id value) {
        check(db_, sqlite3_bind_int64(stmt_, index, value));
    }
    void bind_one(int index, const std::string& value) {
        check(db_, sqlite3_bind_text64(stmt_, index, value.data(), value.size(), SQLITE_TRANSIENT, SQLITE_UTF8));
    }
    // A literal or other C string is not a std::string, and json can also be
    // built from one. Naming the conversion keeps every string call unambiguous.
    void bind_one(int index, const char* value) { bind_one(index, std::string(value)); }
    void bind_one(int index, const json& value) {
        if (value.is_null()) {
            check(db_, sqlite3_bind_null(stmt_, index));
        } else if (value.is_number_integer()) {
            check(db_, sqlite3_bind_int64(stmt_, index, value.get<Id>()));
        } else {
            bind_one(index, value.get<std::string>());
        }
    }

    sqlite3* db_;
    sqlite3_stmt* stmt_ = nullptr;
};

// One current schema. Development databases are squashed rather than migrated:
// any user_version other than 0 (new file) or 6 (this schema) is rejected.
// Version 6 changed the meaning of stored layouts: they are keyed by module
// variant instead of being shared across a module's parameter variants, so an
// older database's layouts cannot be attributed and must be rebuilt.
// Logic blocks and their attribution are authored through REST only. The
// module variant is the owning scope; members resolve by public object name.
// Nesting lives only in logic_block_members: a block's parent is the single
// kind='logic_block' row that names it, so there is no second copy to diverge.
constexpr auto schema = R"sql(
CREATE TABLE source_files (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, mtime INTEGER NOT NULL,
    revision_kind TEXT, revision_id TEXT
);
CREATE TABLE modules (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, parameters TEXT NOT NULL,
    is_default INTEGER NOT NULL CHECK (is_default IN (0, 1)),
    file_id INTEGER NOT NULL REFERENCES source_files(id) ON DELETE CASCADE,
    start_line INTEGER NOT NULL, end_line INTEGER NOT NULL,
    UNIQUE(name, parameters)
);
CREATE UNIQUE INDEX modules_default ON modules(name) WHERE is_default = 1;
CREATE TABLE instances (
    id INTEGER PRIMARY KEY, module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    name TEXT NOT NULL, kind TEXT NOT NULL, parent_instance_id INTEGER REFERENCES instances(id),
    target_module_name TEXT, target_module_id INTEGER REFERENCES modules(id) ON DELETE SET NULL,
    file_id INTEGER NOT NULL REFERENCES source_files(id) ON DELETE CASCADE,
    start_line INTEGER NOT NULL, end_line INTEGER NOT NULL, layout_json TEXT,
    target_parameters TEXT NOT NULL DEFAULT '{}',
    UNIQUE(module_id, name)
);
CREATE INDEX instances_target ON instances(target_module_name);
CREATE TABLE nets (
    id INTEGER PRIMARY KEY, module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    name TEXT NOT NULL, data_type TEXT NOT NULL, layout_json TEXT,
    bit_width INTEGER CHECK (bit_width IS NULL OR (typeof(bit_width) = 'integer' AND bit_width > 0)),
    UNIQUE(module_id, name)
);
CREATE TABLE module_ports (
    module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    name TEXT NOT NULL, direction TEXT NOT NULL, net_id INTEGER REFERENCES nets(id) ON DELETE SET NULL,
    PRIMARY KEY(module_id, name)
);
CREATE TABLE net_endpoints (
    id INTEGER PRIMARY KEY, net_id INTEGER NOT NULL REFERENCES nets(id) ON DELETE CASCADE,
    instance_id INTEGER NOT NULL REFERENCES instances(id) ON DELETE CASCADE,
    port_name TEXT NOT NULL, role TEXT NOT NULL
);
CREATE INDEX endpoints_net ON net_endpoints(net_id);
CREATE INDEX endpoints_instance ON net_endpoints(instance_id);
CREATE TABLE clock_domains (
    id TEXT NOT NULL, module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    clock TEXT NOT NULL, edge TEXT NOT NULL, reset TEXT, reset_edge TEXT,
    PRIMARY KEY(module_id, id), CHECK ((reset IS NULL) = (reset_edge IS NULL))
);
CREATE TABLE functional_blocks (
    id INTEGER PRIMARY KEY, module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    name TEXT NOT NULL, kind TEXT NOT NULL,
    file_id INTEGER NOT NULL REFERENCES source_files(id) ON DELETE CASCADE,
    start_line INTEGER NOT NULL, end_line INTEGER NOT NULL, domain_id TEXT,
    UNIQUE(module_id, name),
    FOREIGN KEY(module_id, domain_id) REFERENCES clock_domains(module_id, id)
);
CREATE TABLE block_accesses (
    block_id INTEGER NOT NULL REFERENCES functional_blocks(id) ON DELETE CASCADE,
    net_id INTEGER NOT NULL REFERENCES nets(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('read', 'write')),
    PRIMARY KEY(block_id, net_id, role)
);
CREATE INDEX block_accesses_net ON block_accesses(net_id);
CREATE TABLE logic_blocks (
    id INTEGER PRIMARY KEY,
    module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    layout_json TEXT,
    UNIQUE(module_id, name)
);
CREATE TABLE logic_block_members (
    logic_block_id INTEGER NOT NULL REFERENCES logic_blocks(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('instance', 'block', 'logic_block')),
    member_id INTEGER NOT NULL,
    PRIMARY KEY (logic_block_id, kind, member_id)
);
CREATE UNIQUE INDEX logic_block_parent ON logic_block_members(member_id) WHERE kind = 'logic_block';
CREATE INDEX logic_block_members_member ON logic_block_members(kind, member_id);
PRAGMA user_version = 6;
)sql";

std::string utf8(const std::filesystem::path& path) {
    const auto value = path.u8string();
    return {reinterpret_cast<const char*>(value.data()), value.size()};
}

void add_name(std::set<std::string>& names, const std::string& name, const std::string& scope) {
    if (name.empty() || !names.insert(name).second) {
        throw std::runtime_error("missing or duplicate name in " + scope + ": " + name);
    }
}

std::map<std::string, Id> validate(const std::vector<SourceSnapshot>& sources,
                                   const std::vector<Module>& modules) {
    std::map<std::string, Id> files;
    for (const auto& source : sources) {
        files.try_emplace(utf8(source.file), source.mtime.time_since_epoch().count());
    }
    const auto check_source = [&files](const SourceRange& range) {
        if (!files.count(utf8(range.file)) || range.start_line < 1 || range.end_line < range.start_line) {
            throw std::runtime_error("invalid source range in " + utf8(range.file));
        }
    };
    std::set<std::pair<std::string, std::string>> module_variants;
    for (const auto& module : modules) {
        if (module.name.empty()) throw std::runtime_error("missing module name");
        if (!module_variants.emplace(module.name, json(module.parameters).dump()).second) {
            throw std::runtime_error("duplicate module variant: " + module.name);
        }
        check_source(module.source);
        std::set<std::string> instance_names, net_names, port_names;
        for (const auto& instance : module.instances) {
            add_name(instance_names, instance.name, module.name);
            check_source(instance.source);
        }
        for (const auto& block : module.blocks) check_source(block.source);
        for (const auto& net : module.nets) add_name(net_names, net.name, module.name);
        for (const auto& port : module.ports) add_name(port_names, port.name, module.name);
        for (const auto& endpoint : module.endpoints) {
            if (!net_names.count(endpoint.net) || !instance_names.count(endpoint.instance)) {
                throw std::runtime_error("unresolved connection in module " + module.name);
            }
        }
    }
    return files;
}

json range(const Statement& row) {
    return {{"file", row.text(0)}, {"start_line", row.number(1)}, {"end_line", row.number(2)}};
}

json layout(const std::string& text, const std::string& name) {
    if (text.empty()) return nullptr;
    auto parsed = json::parse(text, nullptr, false);
    if (!parsed.is_object()) {
        if (!parsed.is_null()) std::cerr << "Warning: invalid layout JSON for " << name << '\n';
        return nullptr;
    }
    return parsed;
}

json parameter_json(const std::string& text) {
    auto parsed = json::parse(text, nullptr, false);
    return parsed.is_object() ? parsed : json::object();
}

// A stored layout is the raw JSON text of an object, or NULL for no layout.
json layout_text(const json& value) { return value.is_object() ? json(value.dump()) : json(nullptr); }

}  // namespace

// Layout bodies accept exactly two top-level members. Each names a class of
// objects and maps hierarchical names to layouts; null means the class is not
// changed, so only keys present in the body are written.
Storage::LayoutMap Storage::layout_map(const json& body, const char* field) {
    LayoutMap layouts;
    if (!body.contains(field) || body[field].is_null()) return layouts;
    const auto& entries = body[field];
    if (!entries.is_object()) {
        throw RequestError(RequestError::Kind::invalid,
                           std::string(field) + " must be an object or null");
    }
    for (const auto& [name, value] : entries.items()) {
        if (!value.is_object() && !value.is_null()) {
            throw RequestError(RequestError::Kind::invalid,
                               std::string(field) + " layout for " + name + " must be an object or null");
        }
        layouts.emplace(name, value);
    }
    return layouts;
}

Storage::Storage(const std::filesystem::path& database) {
    sqlite3* raw = nullptr;
    const auto code = sqlite3_open_v2(utf8(database).c_str(), &raw, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE, nullptr);
    db_.reset(raw);
    if (!raw) throw std::runtime_error("cannot allocate SQLite connection");
    check(raw, code);
    check(raw, sqlite3_busy_timeout(raw, 5000));
    sql(raw, "PRAGMA foreign_keys = ON");
}

void Storage::publish(const std::vector<SourceSnapshot>& sources, const std::vector<Module>& modules) {
    const auto files = validate(sources, modules);
    auto* db = db_.get();
    Transaction transaction(db, "BEGIN IMMEDIATE");
    Id version;
    {
        Statement version_row(db, "PRAGMA user_version");
        if (!version_row.next()) throw std::runtime_error("SQLite schema version unavailable");
        version = version_row.number(0);
    }
    // A new file has version 0 and gets the current schema; version 6 already
    // has it. Anything else is an old or foreign database: refuse before the
    // first write so the transaction rolls back and the file is untouched.
    if (version != 0 && version != 6) {
        throw std::runtime_error("unsupported SQLite schema version: " + std::to_string(version) +
                                 " (expected 6); delete the database and restart");
    }
    if (version == 0) sql(db, schema);

    // A layout belongs to one module variant, so its identity across startup
    // imports is (module name, parameter mapping, local object name). The
    // parameter mapping is the canonical json(module.parameters).dump() text
    // that insert_module stores, matching how logic blocks are rebound.
    sql(db, R"sql(
CREATE TEMP TABLE instance_layout AS
    SELECT m.name AS module, m.parameters AS parameters, i.name AS name,
           i.layout_json AS layout_json
    FROM instances i JOIN modules m ON m.id = i.module_id WHERE i.layout_json IS NOT NULL;
CREATE TEMP TABLE net_layout AS
    SELECT m.name AS module, m.parameters AS parameters, n.name AS name,
           n.layout_json AS layout_json
    FROM nets n JOIN modules m ON m.id = n.module_id WHERE n.layout_json IS NOT NULL;
CREATE UNIQUE INDEX instance_layout_key ON instance_layout(module, parameters, name);
CREATE UNIQUE INDEX net_layout_key ON net_layout(module, parameters, name);
)sql");
    // Logic blocks are authored through REST only, so the analysis never
    // produces them. Capture them by module variant and public name before the
    // analysis rows they may reference are dropped, then rebind by name after
    // the new rows exist; old row ids are never reused. On a new database the
    // tables exist and are empty.
    sql(db, R"sql(
CREATE TEMP TABLE logic_block_saved AS
    SELECT m.name AS module, m.parameters AS parameters, b.name AS name,
           b.layout_json AS layout_json
    FROM logic_blocks b JOIN modules m ON m.id = b.module_id;
CREATE TEMP TABLE logic_member_saved AS
    SELECT m.name AS module, m.parameters AS parameters, b.name AS block, k.kind AS kind,
           CASE k.kind
               WHEN 'instance' THEN (SELECT i.name FROM instances i WHERE i.id = k.member_id)
               WHEN 'block' THEN (SELECT f.name FROM functional_blocks f WHERE f.id = k.member_id)
               ELSE (SELECT l.name FROM logic_blocks l WHERE l.id = k.member_id)
           END AS name
    FROM logic_block_members k
    JOIN logic_blocks b ON b.id = k.logic_block_id
    JOIN modules m ON m.id = b.module_id;
)sql");
    sql(db, "DELETE FROM source_files");
    Statement insert_file(db, "INSERT INTO source_files(path,mtime) VALUES(?1,?2)");
    Statement insert_module(db, R"sql(
INSERT INTO modules(name,parameters,is_default,file_id,start_line,end_line) VALUES(?1,?2,?3,?4,?5,?6)
)sql");
    // ?9 is the owning module name and ?10 its parameter mapping. ?5 is the
    // instance's target_parameters, which names the variant of the referenced
    // module and must not be used to look up the owning variant's layout.
    Statement insert_instance(db, R"sql(
INSERT INTO instances(module_id,name,kind,target_module_name,target_module_id,target_parameters,
                      file_id,start_line,end_line,layout_json)
VALUES(?1,?2,?3,NULLIF(?4,''),(SELECT id FROM modules WHERE name = ?4 AND parameters = ?5),?5,?6,?7,?8,
       (SELECT layout_json FROM instance_layout
        WHERE module = ?9 AND parameters = ?10 AND name = ?2))
)sql");
    Statement insert_net(db, R"sql(
INSERT INTO nets(module_id,name,data_type,layout_json,bit_width)
VALUES(?1,?2,?3,(SELECT layout_json FROM net_layout
                 WHERE module = ?4 AND parameters = ?5 AND name = ?2),NULLIF(?6,0))
)sql");
    Statement insert_port(db, R"sql(
INSERT INTO module_ports(module_id,name,direction,net_id)
VALUES(?1,?2,?3,(SELECT id FROM nets WHERE module_id = ?1 AND name = ?2))
)sql");
    Statement insert_endpoint(db, "INSERT INTO net_endpoints(net_id,instance_id,port_name,role) VALUES(?1,?2,?3,?4)");
    Statement insert_domain(db, R"sql(
INSERT INTO clock_domains(id,module_id,clock,edge,reset,reset_edge)
VALUES(?1,?2,?3,?4,NULLIF(?5,''),NULLIF(?6,''))
)sql");
    Statement insert_block(db, R"sql(
INSERT INTO functional_blocks(module_id,name,kind,file_id,start_line,end_line,domain_id)
VALUES(?1,?2,?3,?4,?5,?6,NULLIF(?7,''))
)sql");
    Statement insert_access(db, "INSERT INTO block_accesses(block_id,net_id,role) VALUES(?1,?2,?3)");

    std::map<std::string, Id> file_ids;
    std::map<std::pair<std::string, std::string>, Id> module_ids;
    for (const auto& [path, mtime] : files) file_ids.emplace(path, insert_file.insert(path, mtime));
    for (const auto& module : modules) {
        const auto& loc = module.source;
        const auto parameters = json(module.parameters).dump();
        module_ids.emplace(std::pair(module.name, parameters),
                           insert_module.insert(module.name, parameters, module.is_default ? Id(1) : Id(0),
                                                file_ids.at(utf8(loc.file)), loc.start_line, loc.end_line));
    }
    for (const auto& module : modules) {
        const auto parameters = json(module.parameters).dump();
        const auto id = module_ids.at(std::pair(module.name, parameters));
        std::map<std::string, Id> instances, nets;
        for (const auto& instance : module.instances) {
            const auto& loc = instance.source;
            const auto kind = instance.target.empty() ? "block" : "module";
            instances.emplace(instance.name, insert_instance.insert(
                id, instance.name, kind, instance.target, json(instance.parameters).dump(),
                file_ids.at(utf8(loc.file)), loc.start_line, loc.end_line, module.name, parameters));
        }
        for (const auto& net : module.nets) {
            nets.emplace(net.name, insert_net.insert(id, net.name, net.data_type, module.name, parameters,
                                                      net.bit_width));
        }
        for (const auto& port : module.ports) insert_port.insert(id, port.name, port.direction);
        for (const auto& endpoint : module.endpoints) {
            insert_endpoint.insert(nets.at(endpoint.net), instances.at(endpoint.instance), endpoint.port, endpoint.role);
        }
        for (const auto& domain : module.domains) {
            insert_domain.insert(domain.id, id, domain.clock, domain.edge, domain.reset, domain.reset_edge);
        }
        std::map<std::string, Id> blocks;
        for (const auto& block : module.blocks) {
            const auto& loc = block.source;
            blocks.emplace(block.name, insert_block.insert(id, block.name, block.kind,
                file_ids.at(utf8(loc.file)), loc.start_line, loc.end_line, block.domain));
        }
        for (const auto& access : module.accesses) {
            insert_access.insert(blocks.at(access.block), nets.at(access.net), access.role);
        }
    }
    // Rebind saved logic blocks onto the new variant rows by (module name,
    // parameter mapping) and block name. Member rows are the only nesting
    // record, so rebinding them by name restores the whole tree.
    sql(db, R"sql(
INSERT INTO logic_blocks(module_id,name,layout_json)
SELECT m.id, s.name, s.layout_json
FROM logic_block_saved s JOIN modules m ON m.name = s.module AND m.parameters = s.parameters;
WITH resolved AS (
    SELECT b.id AS owner, s.kind AS kind,
           CASE s.kind
               WHEN 'instance' THEN (SELECT i.id FROM instances i WHERE i.module_id = b.module_id AND i.name = s.name)
               WHEN 'block' THEN (SELECT f.id FROM functional_blocks f WHERE f.module_id = b.module_id AND f.name = s.name)
               ELSE (SELECT l.id FROM logic_blocks l WHERE l.module_id = b.module_id AND l.name = s.name)
           END AS member
    FROM logic_member_saved s
    JOIN modules m ON m.name = s.module AND m.parameters = s.parameters
    JOIN logic_blocks b ON b.module_id = m.id AND b.name = s.block
)
INSERT OR IGNORE INTO logic_block_members(logic_block_id,kind,member_id)
SELECT owner,kind,member FROM resolved WHERE member IS NOT NULL;
DROP TABLE logic_block_saved; DROP TABLE logic_member_saved;
)sql");
    sql(db, "DROP TABLE instance_layout; DROP TABLE net_layout");
    transaction.commit();
}

json Storage::module_source(const std::string& name) const {
    Statement query(db_.get(), R"sql(
SELECT f.path,m.start_line,m.end_line FROM modules m JOIN source_files f ON f.id = m.file_id
WHERE m.name = ?1 ORDER BY m.is_default DESC, m.id LIMIT 1
)sql");
    query.bind(name);
    return query.next() ? range(query) : json(nullptr);
}

json Storage::instance_source(const std::string& module, const std::string& instance) const {
    Statement query(db_.get(), R"sql(
SELECT f.path,i.start_line,i.end_line FROM instances i
JOIN modules m ON m.id = i.module_id JOIN source_files f ON f.id = i.file_id
WHERE m.name = ?1 AND i.name = ?2 ORDER BY m.is_default DESC, i.id LIMIT 1
)sql");
    query.bind(module, instance);
    return query.next() ? range(query) : json(nullptr);
}

json Storage::module(const std::string& name,
                     const std::map<std::string, std::string>& parameters) const {
    auto* db = db_.get();
    const auto id = variant(name, parameters);
    if (!id) return nullptr;
    Transaction read(db, "BEGIN");
    json source, module_parameters;
    {
        Statement query(db, R"sql(
SELECT f.path,m.start_line,m.end_line,m.parameters FROM modules m
JOIN source_files f ON f.id = m.file_id WHERE m.id = ?1
)sql");
        query.bind(id);
        if (!query.next()) return nullptr;
        source = range(query);
        module_parameters = parameter_json(query.text(3));
    }
    json ports = json::array(), instances = json::array(), nets = json::array();
    {
        Statement query(db, R"sql(
SELECT p.name,p.direction,n.bit_width FROM module_ports p
LEFT JOIN nets n ON n.id = p.net_id
WHERE p.module_id = ?1 ORDER BY p.rowid
)sql");
        query.bind(id);
        while (query.next()) {
            ports.push_back({{"name", query.text(0)}, {"direction", query.text(1)},
                             {"bit_width", query.nullable_number(2)}});
        }
    }
    {
        Statement query(db, R"sql(
SELECT f.path,i.start_line,i.end_line,i.name,i.target_module_name,i.layout_json,i.target_parameters
FROM instances i JOIN source_files f ON f.id = i.file_id
WHERE i.module_id = ?1 ORDER BY i.id
)sql");
        query.bind(id);
        while (query.next()) {
            instances.push_back({{"name", query.text(3)}, {"target", query.text(4)},
                                 {"parameters", parameter_json(query.text(6))},
                                 {"source", range(query)},
                                 {"layout", layout(query.text(5), query.text(3))}});
        }
    }
    {
        Statement query(db, R"sql(
SELECT n.id,n.name,n.data_type,n.layout_json,n.bit_width FROM nets n
WHERE n.module_id = ?1 ORDER BY n.id
)sql");
        Statement connections(db, R"sql(
SELECT i.name,e.port_name,e.role FROM net_endpoints e JOIN instances i ON i.id = e.instance_id
WHERE e.net_id = ?1 ORDER BY e.id
)sql");
        query.bind(id);
        while (query.next()) {
            json endpoints = json::array();
            connections.bind(query.number(0));
            while (connections.next()) {
                endpoints.push_back({{"instance", connections.text(0)}, {"port", connections.text(1)},
                                     {"role", connections.text(2)}});
            }
            nets.push_back({{"name", query.text(1)}, {"data_type", query.text(2)},
                            {"layout", layout(query.text(3), query.text(1))}, {"endpoints", std::move(endpoints)},
                            {"bit_width", query.nullable_number(4)}});
        }
    }
    json blocks = json::array(), domains = json::array();
    {
        Statement query(db, R"sql(
SELECT d.id,d.clock,d.edge,d.reset,d.reset_edge FROM clock_domains d
WHERE d.module_id = ?1 ORDER BY d.rowid
)sql");
        query.bind(id);
        while (query.next()) {
            domains.push_back({{"id", query.text(0)}, {"clock", query.text(1)}, {"edge", query.text(2)},
                               {"reset", query.nullable_text(3)}, {"reset_edge", query.nullable_text(4)}});
        }
    }
    {
        Statement query(db, R"sql(
SELECT f.path,b.start_line,b.end_line,b.id,b.name,b.kind,b.domain_id FROM functional_blocks b
JOIN source_files f ON f.id = b.file_id
WHERE b.module_id = ?1 ORDER BY b.id
)sql");
        Statement accesses(db, R"sql(
SELECT n.name,a.role FROM block_accesses a JOIN nets n ON n.id = a.net_id
WHERE a.block_id = ?1 ORDER BY a.rowid
)sql");
        query.bind(id);
        while (query.next()) {
            json block_accesses = json::array();
            accesses.bind(query.number(3));
            while (accesses.next()) {
                block_accesses.push_back({{"net", accesses.text(0)}, {"role", accesses.text(1)}});
            }
            blocks.push_back({{"name", query.text(4)}, {"kind", query.text(5)}, {"source", range(query)},
                              {"domain_id", query.nullable_text(6)}, {"accesses", std::move(block_accesses)}});
        }
    }
    read.commit();
    return {{"name", name}, {"parameters", std::move(module_parameters)}, {"source", std::move(source)},
            {"ports", std::move(ports)}, {"instances", std::move(instances)}, {"nets", std::move(nets)},
            {"blocks", std::move(blocks)}, {"domains", std::move(domains)},
            {"logic_blocks", logic_block_rows(id)}};
}

Storage::Id Storage::variant(const std::string& name,
                             const std::map<std::string, std::string>& parameters) const {
    struct Candidate {
        Id id;
        std::map<std::string, std::string> values;
        bool is_default;
    };
    std::vector<Candidate> candidates;
    {
        Statement query(db_.get(), "SELECT id,parameters,is_default FROM modules WHERE name = ?1 ORDER BY id");
        query.bind(name);
        while (query.next()) {
            const auto stored = parameter_json(query.text(1));
            std::map<std::string, std::string> values;
            for (const auto& [key, value] : stored.items()) {
                if (value.is_string()) values.emplace(key, value.get<std::string>());
            }
            candidates.push_back({query.number(0), std::move(values), query.number(2) != 0});
        }
    }
    if (candidates.empty()) return 0;
    if (parameters.empty()) {
        const auto selected = std::ranges::find_if(candidates, [](const Candidate& candidate) {
            return candidate.is_default;
        });
        return selected == candidates.end() ? 0 : selected->id;
    }
    for (const auto& parameter : parameters) {
        const auto known = std::ranges::any_of(candidates, [&](const Candidate& candidate) {
            return candidate.values.contains(parameter.first);
        });
        if (!known) throw QueryError("unknown module parameter: " + parameter.first);
    }
    Id id = 0;
    std::size_t matches = 0;
    for (const auto& candidate : candidates) {
        if (std::ranges::all_of(parameters, [&](const auto& parameter) {
                const auto value = candidate.values.find(parameter.first);
                return value != candidate.values.end() && value->second == parameter.second;
            })) {
            ++matches;
            id = candidate.id;
        }
    }
    if (matches == 0) return 0;
    if (matches > 1) throw QueryError("ambiguous module parameters: " + name);
    return id;
}

Storage::Id Storage::logic_block_id(Id module, const std::string& key) const {
    const auto numeric = !key.empty() && std::ranges::all_of(key, [](char value) {
        return value >= '0' && value <= '9';
    });
    Id id = 0;
    if (numeric) std::from_chars(key.data(), key.data() + key.size(), id);
    Statement query(db_.get(), "SELECT id FROM logic_blocks WHERE id = ?1 AND module_id = ?2");
    if (id) {
        query.bind(id, module);
        if (query.next()) return id;
    }
    Statement by_name(db_.get(), "SELECT id FROM logic_blocks WHERE name = ?1 AND module_id = ?2");
    by_name.bind(key, module);
    return by_name.next() ? by_name.number(0) : 0;
}

Storage::Id Storage::logic_block_by_name(Id module, const std::string& name) const {
    Statement query(db_.get(), "SELECT id FROM logic_blocks WHERE module_id = ?1 AND name = ?2");
    query.bind(module, name);
    return query.next() ? query.number(0) : 0;
}

Storage::Id Storage::member_id(Id module, const std::string& kind, const std::string& name) const {
    const char* statement = kind == "instance"
                                ? "SELECT id FROM instances WHERE module_id = ?1 AND name = ?2"
                                : "SELECT id FROM functional_blocks WHERE module_id = ?1 AND name = ?2";
    Statement query(db_.get(), statement);
    query.bind(module, name);
    return query.next() ? query.number(0) : 0;
}

Storage::Id Storage::parent_id(Id module, const json& value) const {
    if (value.is_null()) return 0;
    if (!value.is_number_integer() && !value.is_string()) {
        throw RequestError(RequestError::Kind::invalid, "parent must be a logic block id, name, or null");
    }
    const auto key = value.is_number_integer() ? std::to_string(value.get<Id>()) : value.get<std::string>();
    const auto id = logic_block_id(module, key);
    if (!id) throw RequestError(RequestError::Kind::invalid, "parent logic block does not exist");
    return id;
}

Storage::Id Storage::parent_of(Id block) const {
    Statement query(db_.get(),
                    "SELECT logic_block_id FROM logic_block_members "
                    "WHERE kind = 'logic_block' AND member_id = ?1");
    query.bind(block);
    return query.next() ? query.number(0) : 0;
}

void Storage::set_parent(Id block, Id parent) {
    Statement detach(db_.get(),
                     "DELETE FROM logic_block_members WHERE kind = 'logic_block' AND member_id = ?1");
    detach.insert(block);
    if (!parent) return;
    Statement attach(db_.get(),
                     "INSERT INTO logic_block_members(logic_block_id,kind,member_id) "
                     "VALUES(?1,'logic_block',?2)");
    attach.insert(parent, block);
}

nlohmann::json Storage::logic_block_rows(Id module) const {
    json rows = json::array();
    {
        Statement query(db_.get(), R"sql(
SELECT b.id,b.name,(
    SELECT k.logic_block_id FROM logic_block_members k
    WHERE k.kind = 'logic_block' AND k.member_id = b.id
),b.layout_json FROM logic_blocks b
WHERE b.module_id = ?1 ORDER BY b.id
)sql");
        query.bind(module);
        while (query.next()) {
            rows.push_back({{"id", query.number(0)}, {"name", query.text(1)},
                            {"parent_id", query.nullable_number(2)},
                            {"layout", layout(query.text(3), query.text(1))}, {"members", json::array()}});
        }
    }
    std::map<Id, json*> by_id;
    for (auto& row : rows) by_id.emplace(row["id"].get<Id>(), &row);
    {
        Statement query(db_.get(), R"sql(
SELECT k.logic_block_id,k.kind,
       CASE k.kind
           WHEN 'instance' THEN (SELECT i.name FROM instances i WHERE i.id = k.member_id)
           WHEN 'block' THEN (SELECT f.name FROM functional_blocks f WHERE f.id = k.member_id)
           ELSE (SELECT l.name FROM logic_blocks l WHERE l.id = k.member_id)
       END
FROM logic_block_members k JOIN logic_blocks b ON b.id = k.logic_block_id
WHERE b.module_id = ?1 ORDER BY k.logic_block_id, k.kind, k.member_id
)sql");
        query.bind(module);
        while (query.next()) {
            const auto owner = by_id.find(query.number(0));
            if (owner != by_id.end() && query.nullable_text(2).is_string()) {
                owner->second->operator[]("members").push_back({{"kind", query.text(1)}, {"name", query.text(2)}});
            }
        }
    }
    return rows;
}

nlohmann::json Storage::logic_blocks(const std::string& module,
                                     const std::map<std::string, std::string>& parameters) const {
    const auto id = variant(module, parameters);
    return id ? logic_block_rows(id) : json(nullptr);
}

nlohmann::json Storage::create_logic_block(const std::string& module,
                                           const std::map<std::string, std::string>& parameters,
                                           const json& body) {
    std::set<std::string> keys;
    for (const auto& [key, value] : body.items()) {
        if (key != "name" && key != "parent" && key != "layout") {
            throw RequestError(RequestError::Kind::invalid, "unknown logic block field: " + key);
        }
        keys.insert(key);
    }
    if (!keys.count("name") || !body["name"].is_string() || body["name"].get<std::string>().empty()) {
        throw RequestError(RequestError::Kind::invalid, "logic block name must be a nonempty string");
    }
    if (body.contains("layout") && !body["layout"].is_null() && !body["layout"].is_object()) {
        throw RequestError(RequestError::Kind::invalid, "logic block layout must be an object or null");
    }
    const auto& name = body["name"].get_ref<const std::string&>();
    const auto layout_text = body.contains("layout") && body["layout"].is_object()
                                 ? json(body["layout"].dump())
                                 : json(nullptr);
    Transaction write(db_.get(), "BEGIN IMMEDIATE");
    const auto module_id = variant(module, parameters);
    if (!module_id) {
        throw RequestError(RequestError::Kind::not_found, "module variant not found: " + module);
    }
    const auto parent = body.contains("parent") ? parent_id(module_id, body["parent"]) : 0;
    if (logic_block_by_name(module_id, name)) {
        throw RequestError(RequestError::Kind::conflict, "logic block already exists: " + name);
    }
    Statement insert(db_.get(), "INSERT INTO logic_blocks(module_id,name,layout_json) VALUES(?1,?2,?3)");
    const auto id = insert.insert(module_id, name, layout_text);
    set_parent(id, parent);
    write.commit();
    return {{"id", id}, {"name", name}};
}

void Storage::update_logic_block(const std::string& module,
                                 const std::map<std::string, std::string>& parameters,
                                 const std::string& block, const json& body) {
    Transaction write(db_.get(), "BEGIN IMMEDIATE");
    const auto module_id = variant(module, parameters);
    if (!module_id) throw RequestError(RequestError::Kind::not_found, "module variant not found: " + module);
    const auto id = logic_block_id(module_id, block);
    if (!id) throw RequestError(RequestError::Kind::not_found, "logic block not found: " + block);
    for (const auto& [key, value] : body.items()) {
        if (key != "name" && key != "parent" && key != "layout") {
            throw RequestError(RequestError::Kind::invalid, "unknown logic block field: " + key);
        }
    }
    if (body.contains("name")) {
        if (!body["name"].is_string() || body["name"].get<std::string>().empty()) {
            throw RequestError(RequestError::Kind::invalid, "logic block name must be a nonempty string");
        }
        const auto& name = body["name"].get_ref<const std::string&>();
        const auto existing = logic_block_by_name(module_id, name);
        if (existing && existing != id) {
            throw RequestError(RequestError::Kind::conflict, "logic block already exists: " + name);
        }
        Statement update(db_.get(), "UPDATE logic_blocks SET name = ?3 WHERE id = ?1 AND module_id = ?2");
        update.insert(id, module_id, name);
    }
    if (body.contains("parent")) {
        const auto parent = parent_id(module_id, body["parent"]);
        if (parent == id) throw RequestError(RequestError::Kind::invalid, "a logic block cannot be its own parent");
        for (auto walk = parent; walk; walk = parent_of(walk)) {
            if (walk == id) throw RequestError(RequestError::Kind::invalid, "logic block parent would form a cycle");
        }
        set_parent(id, parent);
    }
    if (body.contains("layout")) {
        const auto& layout_value = body["layout"];
        if (!layout_value.is_null() && !layout_value.is_object()) {
            throw RequestError(RequestError::Kind::invalid, "logic block layout must be an object or null");
        }
        Statement update(db_.get(), "UPDATE logic_blocks SET layout_json = ?3 WHERE id = ?1 AND module_id = ?2");
        update.insert(id, module_id, layout_value.is_object() ? json(layout_value.dump()) : json(nullptr));
    }
    write.commit();
}

void Storage::delete_logic_block(const std::string& module,
                                 const std::map<std::string, std::string>& parameters,
                                 const std::string& block) {
    Transaction write(db_.get(), "BEGIN IMMEDIATE");
    const auto module_id = variant(module, parameters);
    if (!module_id) throw RequestError(RequestError::Kind::not_found, "module variant not found: " + module);
    const auto id = logic_block_id(module_id, block);
    if (!id) throw RequestError(RequestError::Kind::not_found, "logic block not found: " + block);
    const auto parent = parent_of(id);
    std::vector<Id> children;
    {
        Statement query(db_.get(), "SELECT member_id FROM logic_block_members "
                                   "WHERE logic_block_id = ?1 AND kind = 'logic_block'");
        query.bind(id);
        while (query.next()) children.push_back(query.number(0));
    }
    // Children move up to the deleted block's parent. Its own member rows
    // cascade, and the row naming it as a member is removed explicitly because
    // member_id is a polymorphic reference.
    for (const auto child : children) set_parent(child, parent);
    set_parent(id, 0);
    Statement remove(db_.get(), "DELETE FROM logic_blocks WHERE id = ?1 AND module_id = ?2");
    remove.insert(id, module_id);
    write.commit();
}

void Storage::set_logic_block_members(const std::string& module,
                                      const std::map<std::string, std::string>& parameters,
                                      const std::string& block, const json& body) {
    if (!body.contains("members") || !body["members"].is_array()) {
        throw RequestError(RequestError::Kind::invalid, "body must contain a members array");
    }
    for (const auto& [key, value] : body.items()) {
        if (key != "members") throw RequestError(RequestError::Kind::invalid, "unknown membership field: " + key);
    }
    Transaction write(db_.get(), "BEGIN IMMEDIATE");
    const auto module_id = variant(module, parameters);
    if (!module_id) throw RequestError(RequestError::Kind::not_found, "module variant not found: " + module);
    const auto id = logic_block_id(module_id, block);
    if (!id) throw RequestError(RequestError::Kind::not_found, "logic block not found: " + block);
    std::set<std::pair<std::string, Id>> members;
    for (const auto& member : body["members"]) {
        // A member is exactly {"kind","name"}; anything else is a client error.
        if (!member.is_object() || member.size() != 2 || !member.contains("kind") ||
            !member.contains("name") || !member["kind"].is_string() || !member["name"].is_string()) {
            throw RequestError(RequestError::Kind::invalid,
                               "each member must be an object with exactly kind and name");
        }
        const auto& kind = member["kind"].get_ref<const std::string&>();
        const auto& name = member["name"].get_ref<const std::string&>();
        if (name.empty()) {
            throw RequestError(RequestError::Kind::invalid, "member name must be a nonempty string");
        }
        if (kind != "instance" && kind != "block" && kind != "logic_block") {
            throw RequestError(RequestError::Kind::invalid, "unknown member kind: " + kind);
        }
        Id member_key;
        if (kind == "logic_block") {
            member_key = logic_block_by_name(module_id, name);
            if (!member_key) throw RequestError(RequestError::Kind::invalid, "unknown logic block member: " + name);
            // Ownership must stay acyclic: the edited block may not own itself
            // or any of its ancestors, so its own parent chain may not contain
            // the member. A descendant is a valid member.
            for (auto walk = id; walk; walk = parent_of(walk)) {
                if (walk == member_key) {
                    throw RequestError(RequestError::Kind::invalid,
                                       "a logic block cannot own itself or an ancestor: " + name);
                }
            }
        } else {
            member_key = member_id(module_id, kind, name);
            if (!member_key) throw RequestError(RequestError::Kind::invalid, "unknown " + kind + " member: " + name);
        }
        if (!members.emplace(kind, member_key).second) {
            throw RequestError(RequestError::Kind::invalid, "duplicate member: " + name);
        }
    }
    {
        Statement remove(db_.get(), "DELETE FROM logic_block_members WHERE logic_block_id = ?1");
        remove.insert(id);
        Statement insert(db_.get(), "INSERT INTO logic_block_members(logic_block_id,kind,member_id) VALUES(?1,?2,?3)");
        for (const auto& [kind, member_key] : members) {
            // A child block's own membership row is its only parent link, so it
            // decides the parent and replaces any previous one.
            if (kind == "logic_block") set_parent(member_key, id);
            else insert.insert(id, kind, member_key);
        }
    }
    write.commit();
}

void Storage::write_layouts(Id module, const char* table, const LayoutMap& layouts) const {
    // Both tables expose the same (module_id, name) key and layout_json column.
    const auto instances = std::string_view(table) == "instances";
    Statement select(db_.get(), instances ? "SELECT id FROM instances WHERE module_id = ?1 AND name = ?2"
                                          : "SELECT id FROM nets WHERE module_id = ?1 AND name = ?2");
    Statement update(db_.get(),
                     instances ? "UPDATE instances SET layout_json = ?3 WHERE id = ?1 AND module_id = ?2"
                               : "UPDATE nets SET layout_json = ?3 WHERE id = ?1 AND module_id = ?2");
    for (const auto& [name, value] : layouts) {
        select.bind(module, name);
        if (!select.next()) {
            throw RequestError(RequestError::Kind::not_found, std::string(table) + " not found: " + name);
        }
        update.insert(select.number(0), module, layout_text(value));
    }
}

void Storage::write_layout(const std::string& module, const std::map<std::string, std::string>& parameters,
                           const LayoutMap& instances, const LayoutMap& nets) {
    Transaction write(db_.get(), "BEGIN IMMEDIATE");
    const auto module_id = variant(module, parameters);
    if (!module_id) throw RequestError(RequestError::Kind::not_found, "module variant not found: " + module);
    // SQLite's UNIQUE(module_id, name) makes each pair resolve to one row. The
    // Transaction rolls back on any rejection, so an unknown name leaves every
    // other layout in the request unwritten as well.
    write_layouts(module_id, "instances", instances);
    write_layouts(module_id, "nets", nets);
    write.commit();
}

}  // namespace live_schematic
