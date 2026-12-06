#include "storage/storage.hpp"

#include <algorithm>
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

    sqlite3* db_;
    sqlite3_stmt* stmt_ = nullptr;
};

constexpr auto schema = R"sql(
CREATE TABLE source_files (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, mtime INTEGER NOT NULL,
    revision_kind TEXT, revision_id TEXT
);
CREATE TABLE modules (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
    file_id INTEGER NOT NULL REFERENCES source_files(id) ON DELETE CASCADE,
    start_line INTEGER NOT NULL, end_line INTEGER NOT NULL
);
CREATE TABLE instances (
    id INTEGER PRIMARY KEY, module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    name TEXT NOT NULL, kind TEXT NOT NULL, parent_instance_id INTEGER REFERENCES instances(id),
    target_module_name TEXT, target_module_id INTEGER REFERENCES modules(id) ON DELETE SET NULL,
    file_id INTEGER NOT NULL REFERENCES source_files(id) ON DELETE CASCADE,
    start_line INTEGER NOT NULL, end_line INTEGER NOT NULL, layout_json TEXT,
    UNIQUE(module_id, name)
);
CREATE TABLE nets (
    id INTEGER PRIMARY KEY, module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    name TEXT NOT NULL, data_type TEXT NOT NULL, layout_json TEXT,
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
CREATE INDEX instances_target ON instances(target_module_name);
CREATE INDEX endpoints_net ON net_endpoints(net_id);
CREATE INDEX endpoints_instance ON net_endpoints(instance_id);
PRAGMA user_version = 1;
)sql";

constexpr auto schema_v2 = R"sql(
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
PRAGMA user_version = 2;
)sql";

constexpr auto schema_v3 = R"sql(
ALTER TABLE nets ADD COLUMN bit_width INTEGER
    CHECK (bit_width IS NULL OR (typeof(bit_width) = 'integer' AND bit_width > 0));
PRAGMA user_version = 3;
)sql";

constexpr auto schema_v4 = R"sql(
DROP TABLE modules;
CREATE TABLE modules (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, parameters TEXT NOT NULL,
    is_default INTEGER NOT NULL CHECK (is_default IN (0, 1)),
    file_id INTEGER NOT NULL REFERENCES source_files(id) ON DELETE CASCADE,
    start_line INTEGER NOT NULL, end_line INTEGER NOT NULL,
    UNIQUE(name, parameters)
);
CREATE UNIQUE INDEX modules_default ON modules(name) WHERE is_default = 1;
ALTER TABLE instances ADD COLUMN target_parameters TEXT NOT NULL DEFAULT '{}';
PRAGMA user_version = 4;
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

}  // namespace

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
    if (version < 0 || version > 4) {
        throw std::runtime_error("unsupported SQLite schema version: " + std::to_string(version));
    }
    if (version == 0) sql(db, schema);
    if (version < 2) sql(db, schema_v2);
    if (version < 3) sql(db, schema_v3);

    // Module and local object names are the layout identity across startup imports.
    // Parameter variants share a name, and one module-level layout wins.
    sql(db, R"sql(
CREATE TEMP TABLE instance_layout AS
    SELECT m.name AS module, i.name AS name, MAX(i.layout_json) AS layout_json
    FROM instances i JOIN modules m ON m.id = i.module_id WHERE i.layout_json IS NOT NULL
    GROUP BY m.name, i.name;
CREATE TEMP TABLE net_layout AS
    SELECT m.name AS module, n.name AS name, MAX(n.layout_json) AS layout_json
    FROM nets n JOIN modules m ON m.id = n.module_id WHERE n.layout_json IS NOT NULL
    GROUP BY m.name, n.name;
CREATE UNIQUE INDEX instance_layout_key ON instance_layout(module, name);
CREATE UNIQUE INDEX net_layout_key ON net_layout(module, name);
DELETE FROM source_files;
)sql");
    if (version < 4) sql(db, schema_v4);
    Statement insert_file(db, "INSERT INTO source_files(path,mtime) VALUES(?1,?2)");
    Statement insert_module(db, R"sql(
INSERT INTO modules(name,parameters,is_default,file_id,start_line,end_line) VALUES(?1,?2,?3,?4,?5,?6)
)sql");
    Statement insert_instance(db, R"sql(
INSERT INTO instances(module_id,name,kind,target_module_name,target_module_id,target_parameters,
                      file_id,start_line,end_line,layout_json)
VALUES(?1,?2,?3,NULLIF(?4,''),(SELECT id FROM modules WHERE name = ?4 AND parameters = ?5),?5,?6,?7,?8,
       (SELECT layout_json FROM instance_layout WHERE module = ?9 AND name = ?2))
)sql");
    Statement insert_net(db, R"sql(
INSERT INTO nets(module_id,name,data_type,layout_json,bit_width)
VALUES(?1,?2,?3,(SELECT layout_json FROM net_layout WHERE module = ?4 AND name = ?2),NULLIF(?5,0))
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
        const auto id = module_ids.at(std::pair(module.name, json(module.parameters).dump()));
        std::map<std::string, Id> instances, nets;
        for (const auto& instance : module.instances) {
            const auto& loc = instance.source;
            const auto kind = instance.target.empty() ? "block" : "module";
            instances.emplace(instance.name, insert_instance.insert(
                id, instance.name, kind, instance.target, json(instance.parameters).dump(),
                file_ids.at(utf8(loc.file)), loc.start_line, loc.end_line, module.name));
        }
        for (const auto& net : module.nets) {
            nets.emplace(net.name, insert_net.insert(id, net.name, net.data_type, module.name, net.bit_width));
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
    struct Variant {
        Id id;
        std::map<std::string, std::string> values;
        bool is_default;
    };
    auto* db = db_.get();
    Transaction read(db, "BEGIN");
    std::vector<Variant> variants;
    {
        Statement query(db, "SELECT id,parameters,is_default FROM modules WHERE name = ?1 ORDER BY id");
        query.bind(name);
        while (query.next()) {
            const auto stored = parameter_json(query.text(1));
            std::map<std::string, std::string> values;
            for (const auto& [key, value] : stored.items()) {
                if (value.is_string()) values.emplace(key, value.get<std::string>());
            }
            variants.push_back({query.number(0), std::move(values), query.number(2) != 0});
        }
    }
    if (variants.empty()) return nullptr;
    Id id = 0;
    if (parameters.empty()) {
        const auto selected = std::ranges::find_if(variants, [](const Variant& variant) {
            return variant.is_default;
        });
        if (selected == variants.end()) return nullptr;
        id = selected->id;
    } else {
        for (const auto& parameter : parameters) {
            const auto known = std::ranges::any_of(variants, [&](const Variant& variant) {
                return variant.values.contains(parameter.first);
            });
            if (!known) throw QueryError("unknown module parameter: " + parameter.first);
        }
        std::size_t matches = 0;
        for (const auto& variant : variants) {
            if (std::ranges::all_of(parameters, [&](const auto& parameter) {
                    const auto value = variant.values.find(parameter.first);
                    return value != variant.values.end() && value->second == parameter.second;
                })) {
                ++matches;
                id = variant.id;
            }
        }
        if (matches == 0) return nullptr;
        if (matches > 1) throw QueryError("ambiguous module parameters: " + name);
    }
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
            {"blocks", std::move(blocks)}, {"domains", std::move(domains)}};
}

}  // namespace live_schematic
