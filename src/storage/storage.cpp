#include "storage/storage.hpp"

#include "project/filelist.hpp"

#include <algorithm>
#include <charconv>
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
    const auto code = sqlite3_exec(db, text, nullptr, nullptr, nullptr);
    check(db, code);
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

    // A write whose new row id is not needed: an upsert that took its update
    // branch reports none, so such a caller reads the id back separately.
    template<class... Args>
    void run(const Args&... args) {
        bind(args...);
        check(db_, sqlite3_step(stmt_), SQLITE_DONE);
    }

    // Statements are finalized, not reset, so a read that returned its last row
    // must be reset before the next write or it keeps its lock on the table.
    void reset() { check(db_, sqlite3_reset(stmt_)); }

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
// any user_version other than 0 (new file) or 12 (this schema) is rejected.
// Version 12 makes a member belong to at most one logic block and keeps logic
// block ids across republish, with AUTOINCREMENT so a deleted id is never reused.
// Version 11 adds optional source ranges to nets and module_ports: file_id is
// nullable and, when present, refers to the published source file together with
// start_line and end_line; all three are null or all three are set.
// Version 10 adds module_inputs: the files and mtimes one module variant was
// computed from, which is what makes a request reparse an expired variant, and
// analysis_config: the include environment and file sets behind the library,
// stored as text. A different configuration clears module_inputs, because those
// mtimes belong to graphs computed under other macros.
// Version 9 adds module_declarations, the start-up index of which source file
// declares which module. from_library marks a `-v` file, which is indexed only
// when a request closure reaches it; headers are never indexed.
// Version 8 splits reset detection by kind and records block enables. A clock
// domain now says whether its reset is asynchronous (an edge in the event list)
// or synchronous (a structural reset inside the clocked body), which a sync
// domain keeps as null reset_edge; block_enables names the input ports that gate
// a block separately from its data reads, because block_accesses.role is
// restricted to read and write.
// Version 7 made a layout the whole-canvas document of one module variant: it
// lives in module_layouts, is opaque to the backend, and carries no foreign
// key, so reparse neither reads nor rewrites it and a variant that disappears
// from the analysis keeps its document until the variant comes back.
// Logic blocks come from REST or from the automatic candidates created when a
// variant is first published. The module variant is the owning scope; members
// resolve by public object name. Nesting lives only in logic_block_members: a
// block's parent is the single kind='logic_block' row that names it, so there is
// no second copy to diverge. UNIQUE(kind, member_id) makes every member belong
// to at most one logic block and also serves the parent lookup, so no separate
// parent index is needed.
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
    start_line INTEGER NOT NULL, end_line INTEGER NOT NULL,
    target_parameters TEXT NOT NULL DEFAULT '{}',
    UNIQUE(module_id, name)
);
CREATE INDEX instances_target ON instances(target_module_name);
CREATE TABLE nets (
    id INTEGER PRIMARY KEY, module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    name TEXT NOT NULL, data_type TEXT NOT NULL,
    bit_width INTEGER CHECK (bit_width IS NULL OR (typeof(bit_width) = 'integer' AND bit_width > 0)),
    file_id INTEGER REFERENCES source_files(id) ON DELETE CASCADE,
    start_line INTEGER, end_line INTEGER,
    UNIQUE(module_id, name),
    CHECK ((file_id IS NULL) = (start_line IS NULL) AND (file_id IS NULL) = (end_line IS NULL)),
    CHECK (start_line IS NULL OR (typeof(start_line) = 'integer' AND typeof(end_line) = 'integer'
                                  AND start_line >= 1 AND start_line <= end_line))
);
CREATE TABLE module_ports (
    module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    name TEXT NOT NULL, direction TEXT NOT NULL, net_id INTEGER REFERENCES nets(id) ON DELETE SET NULL,
    file_id INTEGER REFERENCES source_files(id) ON DELETE CASCADE,
    start_line INTEGER, end_line INTEGER,
    PRIMARY KEY(module_id, name),
    CHECK ((file_id IS NULL) = (start_line IS NULL) AND (file_id IS NULL) = (end_line IS NULL)),
    CHECK (start_line IS NULL OR (typeof(start_line) = 'integer' AND typeof(end_line) = 'integer'
                                  AND start_line >= 1 AND start_line <= end_line))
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
    reset_kind TEXT CHECK (reset_kind IN ('sync', 'async')),
    PRIMARY KEY(module_id, id),
    -- reset and reset_kind are set together; only an asynchronous reset has an
    -- edge, since a synchronous one carries no reliable polarity.
    CHECK ((reset IS NULL) = (reset_kind IS NULL)),
    CHECK (reset_kind IS NOT 'async' OR reset_edge IS NOT NULL),
    CHECK (reset_kind IS NOT 'sync' OR reset_edge IS NULL)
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
-- The input ports that gate a block, in source order. Deliberately a separate
-- table: an enable is not a data access and block_accesses.role rejects it.
CREATE TABLE block_enables (
    block_id INTEGER NOT NULL REFERENCES functional_blocks(id) ON DELETE CASCADE,
    net_id   INTEGER NOT NULL REFERENCES nets(id) ON DELETE CASCADE,
    ordinal  INTEGER NOT NULL,
    PRIMARY KEY (block_id, net_id)
);
CREATE INDEX block_enables_net ON block_enables(net_id);
CREATE TABLE logic_blocks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    UNIQUE(module_id, name)
);
CREATE TABLE logic_block_members (
    logic_block_id INTEGER NOT NULL REFERENCES logic_blocks(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('instance', 'block', 'logic_block')),
    member_id INTEGER NOT NULL,
    PRIMARY KEY (logic_block_id, kind, member_id)
);
CREATE UNIQUE INDEX logic_block_members_member ON logic_block_members(kind, member_id);
-- Which module each ordinary source file declares, as the start-up scan found
-- it, plus the `-v` files a request closure has admitted. A file reaches this
-- table only through source_files, so deleting a file cascades its declarations
-- away. from_library marks a `-v` file; headers never reach this table.
CREATE TABLE module_declarations (
    file_id INTEGER NOT NULL REFERENCES source_files(id) ON DELETE CASCADE,
    module_name TEXT NOT NULL,
    from_library INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (module_name, file_id)
);
CREATE INDEX module_declarations_file ON module_declarations(file_id);
-- The files that determined one module variant, with the mtime each had when it
-- was analysed. A request only serves the variant while every row still matches
-- the file on disk; a missing file counts as expired and triggers a reparse.
CREATE TABLE module_inputs (
    module_id INTEGER NOT NULL REFERENCES modules(id) ON DELETE CASCADE,
    file_id INTEGER NOT NULL REFERENCES source_files(id) ON DELETE CASCADE,
    mtime INTEGER NOT NULL,
    PRIMARY KEY (module_id, file_id)
);
-- The configuration behind the library: include environment and the exact
-- source file sets, in their original order. It is stored as plain text and
-- compared byte for byte, never as a digest, so a collision cannot pass another
-- macro environment off as this one. A different value clears module_inputs, so
-- every variant re-analyses on its next request; the module rows are kept,
-- because only a rescan may prune the accumulated library.
CREATE TABLE analysis_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    configuration TEXT NOT NULL
);
-- One opaque canvas document per module variant. Deliberately no foreign key:
-- a layout must outlive the analysis rows it was drawn from, so it cannot be
-- cascaded away when a variant disappears from a reparse. parameters is the
-- canonical json(module.parameters).dump() text, the same form modules stores.
CREATE TABLE module_layouts (
    module_name TEXT NOT NULL,
    parameters  TEXT NOT NULL,
    layout_json TEXT NOT NULL CHECK (json_valid(layout_json) AND json_type(layout_json) = 'object'),
    updated_at  INTEGER NOT NULL,
    PRIMARY KEY (module_name, parameters)
);
PRAGMA user_version = 12;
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
    const auto check_optional_source = [&check_source](const std::optional<SourceRange>& range) {
        if (range) check_source(*range);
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
        for (const auto& net : module.nets) {
            add_name(net_names, net.name, module.name);
            check_optional_source(net.source);
        }
        for (const auto& port : module.ports) {
            add_name(port_names, port.name, module.name);
            check_optional_source(port.source);
        }
        for (const auto& endpoint : module.endpoints) {
            if (!net_names.count(endpoint.net) || !instance_names.count(endpoint.instance)) {
                throw std::runtime_error("unresolved connection in module " + module.name);
            }
        }
        // Every published variant names the files it was computed from, so only
        // a broken analysis can reach here without any.
        if (module.inputs.empty()) throw std::runtime_error("module without input files: " + module.name);
        for (const auto& input : module.inputs) {
            if (!files.count(utf8(input))) {
                throw std::runtime_error("module input is not a published source file: " + utf8(input));
            }
        }
    }
    return files;
}

json range(const Statement& row, int column = 0) {
    return {{"file", row.text(column)}, {"start_line", row.number(column + 1)},
            {"end_line", row.number(column + 2)}};
}

json nullable_range(const Statement& row, int column) {
    return row.nullable_text(column).is_null() ? json(nullptr) : range(row, column);
}

struct SourceColumns {
    json file = nullptr, start_line = nullptr, end_line = nullptr;
};

SourceColumns source_columns(const std::optional<SourceRange>& source,
                             const std::map<std::string, Id>& files) {
    if (!source) return {};
    return {json(files.at(utf8(source->file))), json(source->start_line), json(source->end_line)};
}

json parameter_json(const std::string& text) {
    auto parsed = json::parse(text, nullptr, false);
    return parsed.is_object() ? parsed : json::object();
}

// The module_layouts key of one module variant: its name and its parameters
// column text, the canonical json(module.parameters).dump() form. module is the
// id resolved by Storage::variant, so it names exactly one row.
struct VariantKey {
    std::string name, parameters;
};

VariantKey variant_key(sqlite3* db, Id module) {
    Statement query(db, "SELECT name,parameters FROM modules WHERE id = ?1");
    query.bind(module);
    if (!query.next()) {
        throw std::runtime_error("module variant disappeared: " + std::to_string(module));
    }
    return {query.text(0), query.text(1)};
}

// A member request list, validated structurally and kept in input order.
std::vector<std::pair<std::string, std::string>> parse_members(const json& members) {
    if (!members.is_array()) {
        throw RequestError(RequestError::Kind::invalid, "body must contain a members array");
    }
    std::vector<std::pair<std::string, std::string>> result;
    for (const auto& member : members) {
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
        result.emplace_back(kind, name);
    }
    return result;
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

void Storage::publish(const std::vector<SourceSnapshot>& sources,
                      const std::vector<SourceDeclaration>& declarations,
                      const std::vector<Module>& modules) {
    const auto files = validate(sources, modules);
    for (const auto& declaration : declarations) {
        if (!files.count(utf8(declaration.file))) {
            throw std::runtime_error("declaration for an unknown source file: " + utf8(declaration.file));
        }
    }
    auto* db = db_.get();
    Transaction transaction(db, "BEGIN IMMEDIATE");
    Id version;
    {
        Statement version_row(db, "PRAGMA user_version");
        if (!version_row.next()) throw std::runtime_error("SQLite schema version unavailable");
        version = version_row.number(0);
    }
    // A new file has version 0 and gets the current schema; version 12 already
    // has it. Anything else is an old or foreign database: refuse before the
    // first write so the transaction rolls back and the file is untouched.
    if (version != 0 && version != 12) {
        throw std::runtime_error("unsupported SQLite schema version: " + std::to_string(version) +
                                 " (expected 12); delete the database and restart");
    }
    if (version == 0) sql(db, schema);

    Statement upsert_file(db, R"sql(
INSERT INTO source_files(path,mtime) VALUES(?1,?2)
ON CONFLICT(path) DO UPDATE SET mtime = excluded.mtime
)sql");
    // The index grows; a declaration already present keeps its row and gets its
    // origin refreshed, so a `-v` file admitted by a request becomes indexed
    // without a second row.
    Statement declared(db, R"sql(
INSERT INTO module_declarations(file_id,module_name,from_library) VALUES(?1,?2,?3)
ON CONFLICT(module_name,file_id) DO UPDATE SET from_library = excluded.from_library
)sql");

    // An upsert that takes its update branch reports no new row id, so the id is
    // read back by path. The read's statement must be reset before the next
    // step, or SQLite keeps it open and locks the table for writing.
    std::map<std::string, Id> file_ids;
    Statement find_file(db, "SELECT id FROM source_files WHERE path = ?1");
    for (const auto& [path, mtime] : files) {
        upsert_file.run(path, mtime);
        find_file.bind(path);
        if (!find_file.next()) throw std::runtime_error("source file upsert returned no row: " + path);
        file_ids.emplace(path, find_file.number(0));
        find_file.reset();
    }
    // Only the variants of files that were really analysed are indexed; a file
    // that declares nothing adds no row.
    for (const auto& declaration : declarations) {
        const auto file = file_ids.at(utf8(declaration.file));
        for (const auto& module : declaration.modules) {
            declared.insert(file, module, declaration.from_library ? Id(1) : Id(0));
        }
    }
    // The start-up publish stops here: it writes the schema, the source
    // snapshots and the index, and leaves every existing module row (and its
    // module_inputs) untouched.
    if (modules.empty()) {
        transaction.commit();
        return;
    }
    // Layouts are not part of the analysis: module_layouts has no foreign key
    // and is never read, rewritten, or pruned here. This is the point of the
    // table. Logic blocks are captured by module variant and public name BEFORE
    // the rows their members point at are dropped, and rebound by name after the
    // new rows exist; old row ids are never reused. Capture is whole, not per
    // module, because a block of one module may name an object of another one.
    // Automatic candidates are inserted below only for variants that did not
    // exist before this publish, never for a replaced one.
    sql(db, R"sql(
CREATE TEMP TABLE logic_block_saved AS
    SELECT b.id AS id, m.name AS module, m.parameters AS parameters, b.name AS name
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
    // A replaced variant gives up its id; the new row is inserted later and the
    // rebound logic blocks are linked to it then.
    Statement clear_module(db, "DELETE FROM modules WHERE id = ?1");
    Statement insert_module(db, R"sql(
INSERT INTO modules(name,parameters,is_default,file_id,start_line,end_line) VALUES(?1,?2,?3,?4,?5,?6)
)sql");
    // ?4 is the instance's target module name and ?5 the id of the variant that
    // its ?6 target_parameters select, resolved by the caller because that
    // variant may be inserted later in the same publish.
    Statement insert_instance(db, R"sql(
INSERT INTO instances(module_id,name,kind,target_module_name,target_module_id,target_parameters,
                      file_id,start_line,end_line)
VALUES(?1,?2,?3,NULLIF(?4,''),NULLIF(?5,0),?6,?7,?8,?9)
)sql");
    // ?4 is the bit width, zero meaning unknown; NULLIF stores it as NULL.
    Statement insert_net(db, R"sql(
INSERT INTO nets(module_id,name,data_type,bit_width,file_id,start_line,end_line)
VALUES(?1,?2,?3,NULLIF(?4,0),?5,?6,?7)
)sql");
    Statement insert_port(db, R"sql(
INSERT INTO module_ports(module_id,name,direction,net_id,file_id,start_line,end_line)
VALUES(?1,?2,?3,(SELECT id FROM nets WHERE module_id = ?1 AND name = ?2),?4,?5,?6)
)sql");
    Statement insert_endpoint(db, "INSERT INTO net_endpoints(net_id,instance_id,port_name,role) VALUES(?1,?2,?3,?4)");
    Statement insert_domain(db, R"sql(
INSERT INTO clock_domains(id,module_id,clock,edge,reset,reset_edge,reset_kind)
VALUES(?1,?2,?3,?4,NULLIF(?5,''),NULLIF(?6,''),NULLIF(?7,''))
)sql");
    Statement insert_block(db, R"sql(
INSERT INTO functional_blocks(module_id,name,kind,file_id,start_line,end_line,domain_id)
VALUES(?1,?2,?3,?4,?5,?6,NULLIF(?7,''))
)sql");
    Statement insert_access(db, "INSERT INTO block_accesses(block_id,net_id,role) VALUES(?1,?2,?3)");
    Statement insert_enable(db, "INSERT INTO block_enables(block_id,net_id,ordinal) VALUES(?1,?2,?3)");
    Statement insert_input(db, "INSERT INTO module_inputs(module_id,file_id,mtime) VALUES(?1,?2,?3)");

    // Every variant of this publish is replaced as a whole, in four passes:
    // look the existing rows up, delete all of them, insert all new rows, then
    // fill the sub-rows. No old and new row of the same variant may coexist,
    // because modules is UNIQUE(name, parameters). The delete must run as one
    // statement: SQLite fires foreign-key actions in the middle of a row
    // deletion, so an instance cascade can report modules.parameters NOT NULL
    // for a row that is already on its way out.
    std::map<std::pair<std::string, std::string>, Id> variant_ids;
    std::set<std::pair<std::string, std::string>> first_publish;
    std::vector<Id> replaced;
    for (const auto& module : modules) {
        const auto key = std::pair(module.name, json(module.parameters).dump());
        auto& id = variant_ids[key];
        Statement lookup(db, "SELECT id FROM modules WHERE name = ?1 AND parameters = ?2");
        lookup.bind(key.first, key.second);
        if (lookup.next()) {
            id = lookup.number(0);
            replaced.push_back(id);
        } else first_publish.insert(key);
    }
    // Variants accumulate: a variant this publish does not produce is kept, as
    // the design requires. Only its is_default flag may have to give way, since
    // a module whose default parameter value changed by a source edit would
    // otherwise leave two defaults behind.
    std::vector<std::pair<std::string, std::string>> defaults;
    for (const auto& module : modules) {
        if (module.is_default) defaults.emplace_back(module.name, json(module.parameters).dump());
    }
    {
        Statement clear_default(db, "UPDATE modules SET is_default = 0 "
                                    "WHERE name = ?1 AND parameters <> ?2 AND is_default = 1");
        for (const auto& [name, parameters] : defaults) clear_default.run(name, parameters);
    }
    for (const auto id : replaced) clear_module.insert(id);
    std::map<std::pair<std::string, std::string>, Id> module_ids;
    for (const auto& module : modules) {
        const auto key = std::pair(module.name, json(module.parameters).dump());
        const auto& loc = module.source;
        module_ids.emplace(key, insert_module.insert(module.name, key.second,
                                                     module.is_default ? Id(1) : Id(0),
                                                     file_ids.at(utf8(loc.file)),
                                                     loc.start_line, loc.end_line));
    }
    for (const auto& module : modules) {
        const auto id = module_ids.at(std::pair(module.name, json(module.parameters).dump()));
        std::map<std::string, Id> instances, nets;
        for (const auto& instance : module.instances) {
            const auto& source = instance.source;
            const auto target_parameters = json(instance.parameters).dump();
            // The target is looked up in this publish's own map rather than in
            // the table, so an instance may name a variant inserted later here.
            const auto target = module_ids.find(std::pair(instance.target, target_parameters));
            const auto target_id = target == module_ids.end() ? 0 : target->second;
            instances.emplace(instance.name, insert_instance.insert(
                id, instance.name, instance.target.empty() ? "block" : "module", instance.target,
                target_id, target_parameters, file_ids.at(utf8(source.file)), source.start_line,
                source.end_line));
        }
        for (const auto& net : module.nets) {
            const auto source = source_columns(net.source, file_ids);
            nets.emplace(net.name, insert_net.insert(id, net.name, net.data_type, net.bit_width,
                                                     source.file, source.start_line, source.end_line));
        }
        for (const auto& port : module.ports) {
            const auto source = source_columns(port.source, file_ids);
            insert_port.insert(id, port.name, port.direction, source.file, source.start_line,
                               source.end_line);
        }
        for (const auto& endpoint : module.endpoints) {
            insert_endpoint.insert(nets.at(endpoint.net), instances.at(endpoint.instance), endpoint.port,
                                   endpoint.role);
        }
        for (const auto& domain : module.domains) {
            insert_domain.insert(domain.id, id, domain.clock, domain.edge, domain.reset, domain.reset_edge,
                                 domain.reset_kind);
        }
        std::map<std::string, Id> blocks;
        for (const auto& block : module.blocks) {
            const auto& source = block.source;
            blocks.emplace(block.name, insert_block.insert(id, block.name, block.kind,
                file_ids.at(utf8(source.file)), source.start_line, source.end_line, block.domain));
        }
        for (const auto& access : module.accesses) {
            insert_access.insert(blocks.at(access.block), nets.at(access.net), access.role);
        }
        for (const auto& block : module.blocks) {
            for (std::size_t ordinal = 0; ordinal < block.enables.size(); ++ordinal) {
                insert_enable.insert(blocks.at(block.name), nets.at(block.enables[ordinal]), Id(ordinal));
            }
        }
        // The freshness record of this variant: the files and mtimes the graph
        // was computed from. A reparse of another top does not touch it.
        for (const auto& input : module.inputs) {
            const auto path = utf8(input);
            insert_input.insert(id, file_ids.at(path), files.at(path));
        }
    }
    // Rebind saved logic blocks onto the new variant rows by (module name,
    // parameter mapping) and block name. Member rows are the only nesting
    // record, so rebinding them by name restores the whole tree. Only the
    // blocks of variants this publish replaced are recreated: the blocks of an
    // untouched module still own their original rows, and a block of a retired
    // variant has nothing to attach to.
    sql(db, R"sql(
INSERT INTO logic_blocks(id,module_id,name)
SELECT s.id, m.id, s.name
FROM logic_block_saved s JOIN modules m ON m.name = s.module AND m.parameters = s.parameters
WHERE NOT EXISTS (SELECT 1 FROM logic_blocks b WHERE b.id = s.id);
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
    // Automatic logic blocks exist only on a variant's first publish. All block
    // rows are inserted before their member rows so a parent can name a child
    // candidate inserted in the same transaction. An unresolved member or a
    // duplicate name throws and rolls the whole publish back.
    Statement insert_logic_block(db, "INSERT INTO logic_blocks(module_id,name) VALUES(?1,?2)");
    Statement find_instance(db, "SELECT id FROM instances WHERE module_id = ?1 AND name = ?2");
    Statement find_block(db, "SELECT id FROM functional_blocks WHERE module_id = ?1 AND name = ?2");
    Statement insert_logic_member(db,
        "INSERT INTO logic_block_members(logic_block_id,kind,member_id) VALUES(?1,?2,?3)");
    std::map<std::pair<std::string, std::string>, std::map<std::string, Id>> automatic;
    for (const auto& module : modules) {
        const auto key = std::pair(module.name, json(module.parameters).dump());
        if (!first_publish.contains(key)) continue;
        const auto module_id = module_ids.at(key);
        auto& ids = automatic[key];
        for (const auto& candidate : module.logic_blocks) {
            if (candidate.name.empty()) throw std::runtime_error("automatic logic block without a name");
            if (ids.contains(candidate.name)) {
                throw std::runtime_error("duplicate automatic logic block: " + candidate.name);
            }
            ids.emplace(candidate.name, insert_logic_block.insert(module_id, candidate.name));
        }
    }
    for (const auto& module : modules) {
        const auto key = std::pair(module.name, json(module.parameters).dump());
        const auto found = automatic.find(key);
        if (found == automatic.end()) continue;
        const auto module_id = module_ids.at(key);
        for (const auto& candidate : module.logic_blocks) {
            const auto owner = found->second.at(candidate.name);
            for (const auto& member : candidate.members) {
                Id member_id = 0;
                if (member.kind == "logic_block") {
                    if (const auto child = found->second.find(member.name); child != found->second.end()) {
                        member_id = child->second;
                    }
                } else if (member.kind == "instance" || member.kind == "block") {
                    auto& lookup = member.kind == "instance" ? find_instance : find_block;
                    lookup.bind(module_id, member.name);
                    if (lookup.next()) member_id = lookup.number(0);
                    lookup.reset();
                } else {
                    throw std::runtime_error("unknown automatic logic block member kind: " + member.kind);
                }
                if (!member_id) {
                    throw std::runtime_error("unresolved automatic logic block member: " + member.name);
                }
                insert_logic_member.insert(owner, member.kind, member_id);
            }
        }
    }
    transaction.commit();
}

json Storage::module_source(const std::string& name,
                            const std::map<std::string, std::string>& parameters) const {
    const auto id = variant(name, parameters);
    if (!id) return nullptr;
    Statement query(db_.get(), R"sql(
SELECT f.path,m.start_line,m.end_line FROM modules m JOIN source_files f ON f.id = m.file_id
WHERE m.id = ?1
)sql");
    query.bind(id);
    return query.next() ? range(query) : json(nullptr);
}

void Storage::set_configuration(const std::string& configuration) {
    auto* db = db_.get();
    Transaction write(db, "BEGIN IMMEDIATE");
    std::string stored;
    {
        Statement query(db, "SELECT configuration FROM analysis_config WHERE id = 1");
        if (query.next()) stored = query.text(0);
    }
    if (stored == configuration) {
        write.commit();
        return;
    }
    // The recorded mtimes belong to graphs computed under another include
    // environment or file set. Clearing module_inputs is enough: a variant with
    // no records is stale, so the next request for it re-analyses and writes its
    // own records. Deleting module rows would drop the accumulated library that
    // incremental publishing deliberately keeps.
    sql(db, "DELETE FROM module_inputs");
    Statement replace(db, R"sql(
INSERT INTO analysis_config(id,configuration) VALUES(1,?1)
ON CONFLICT(id) DO UPDATE SET configuration = excluded.configuration
)sql");
    replace.run(configuration);
    write.commit();
}

void Storage::rescan(const std::vector<SourceDeclaration>& ordinary,
                     const std::set<std::string>& library,
                     const std::set<std::filesystem::path>& expired) {
    auto* db = db_.get();
    Transaction write(db, "BEGIN IMMEDIATE");
    // One image of what the ordinary files declare now, keyed by the source
    // file's path, which is how the declaration index names a file as well.
    sql(db, "CREATE TEMP TABLE rescan_declared (path TEXT NOT NULL, module_name TEXT NOT NULL)");
    {
        Statement declared(db, "INSERT INTO rescan_declared(path,module_name) VALUES(?1,?2)");
        for (const auto& file : ordinary) {
            for (const auto& name : file.modules) declared.run(utf8(file.file), name);
        }
    }
    // A module is a candidate for removal when the ordinary index attributed it
    // to the file that published it and no ordinary file declares the name any
    // more. A module is its name, not a (file, name) pair: a declaration that
    // moved to another file was located again by this scan and keeps every row.
    // A module that only a header or a macro produced has no ordinary index row
    // and is never a candidate, and a `-v` text that still declares the name
    // keeps it, because the library answer stands until a start reads the file
    // again.
    sql(db, R"sql(
CREATE TEMP TABLE rescan_gone (name TEXT PRIMARY KEY);
INSERT INTO rescan_gone(name)
SELECT DISTINCT d.module_name
FROM module_declarations d
JOIN modules m ON m.name = d.module_name AND m.file_id = d.file_id
WHERE d.from_library = 0
  AND NOT EXISTS (SELECT 1 FROM rescan_declared n
                  WHERE n.module_name = d.module_name);
)sql");
    {
        Statement keep(db, "DELETE FROM rescan_gone WHERE name = ?1");
        for (const auto& name : library) keep.insert(name);
    }
    // A module proved gone loses every parameter variant, and the foreign keys
    // take its instances, nets, ports, endpoints, clock domains, blocks, logic
    // blocks, members and module_inputs with them. Its layouts and its source
    // files stay: neither is part of the analysis.
    sql(db, "DELETE FROM modules WHERE name IN (SELECT name FROM rescan_gone)");
    // A declaration this rescan is the first to see was unknown when the
    // instances that name it were analysed, so their owner graphs have to be
    // computed again; publishing binds every instance whose target is published,
    // so an owner that was current is never expired here. A file whose text
    // changed behind an unchanged mtime is the other case: a variant's freshness
    // is one record over all its files, so a change expires the owner's whole
    // record. Both delete records of owners, never a single row of one.
    sql(db, "CREATE TEMP TABLE rescan_owners (module_id INTEGER PRIMARY KEY)");
    sql(db, R"sql(
INSERT OR IGNORE INTO rescan_owners(module_id)
SELECT DISTINCT i.module_id
FROM instances i JOIN module_inputs m ON m.module_id = i.module_id
WHERE i.target_module_id IS NULL
  AND i.target_module_name IN (SELECT n.module_name FROM rescan_declared n
                               EXCEPT SELECT d.module_name FROM module_declarations d)
)sql");
    // A text that changed behind an unchanged mtime left every variant computed
    // from it stale without moving any mtime. The path is matched in SQL by name
    // rather than carried out of a read: a column value is only valid while its
    // statement holds that result row.
    {
        Statement owners(db, R"sql(
INSERT OR IGNORE INTO rescan_owners(module_id)
SELECT DISTINCT i.module_id
FROM module_inputs i JOIN source_files f ON f.id = i.file_id
WHERE f.path = ?1
)sql");
        for (const auto& file : expired) owners.run(utf8(file));
    }
    sql(db, "DELETE FROM module_inputs WHERE module_id IN (SELECT module_id FROM rescan_owners)");
    // The index is rebuilt, not merged. An ordinary file states exactly what it
    // declares now, so its earlier rows are dropped even when its mtime never
    // moved, and a file that left the list states nothing. A `-v` row records
    // what a request closure admitted from a library file and is never dropped
    // here; if the very same declaration is ordinary now, the ordinary scan
    // wins instead of colliding with the row that is already there.
    sql(db, "DELETE FROM module_declarations WHERE from_library = 0");
    sql(db, R"sql(
INSERT INTO module_declarations(file_id,module_name,from_library)
SELECT f.id,n.module_name,0
FROM rescan_declared n JOIN source_files f ON f.path = n.path
ON CONFLICT(module_name,file_id) DO UPDATE SET from_library = 0
)sql");
    sql(db, "DROP TABLE rescan_declared; DROP TABLE rescan_gone; DROP TABLE rescan_owners");
    write.commit();
}

void Storage::reload(const std::string& configuration,
                     const std::vector<SourceSnapshot>& sources,
                     const std::vector<SourceSnapshot>& library,
                     const std::vector<SourceDeclaration>& declarations) {
    auto* db = db_.get();
    Transaction write(db, "BEGIN IMMEDIATE");
    // The reloaded file list is one image: every source snapshot it loaded and
    // every declaration its text has now. The library admission state of the
    // old index is the only thing carried across, so a `-v` file that was never
    // admitted stays out of the index while one a closure reached keeps its
    // rows with the names its new text declares.
    // reload_proof is the one table that survives this transaction: it holds
    // names whose module remains proved by an earlier index row even though the
    // new manifest declares them only in an unadmitted `-v` file, which adds no
    // index row. Such a name must still be a removal candidate on a later reload,
    // so the proof lives in the connection's temp database for the service
    // lifetime and is never written into the persistent schema.
    sql(db, "CREATE TEMP TABLE IF NOT EXISTS reload_proof (name TEXT PRIMARY KEY)");
    sql(db, "CREATE TEMP TABLE reload_files (path TEXT PRIMARY KEY)");
    sql(db, "CREATE TEMP TABLE reload_declared (path TEXT NOT NULL, module_name TEXT NOT NULL, "
            "from_library INTEGER NOT NULL, PRIMARY KEY(path,module_name))");
    sql(db, "CREATE TEMP TABLE reload_admitted (path TEXT PRIMARY KEY)");
    sql(db, "CREATE TEMP TABLE reload_gone (name TEXT PRIMARY KEY)");
    sql(db, "CREATE TEMP TABLE reload_proven (name TEXT PRIMARY KEY)");
    {
        Statement file(db, "INSERT OR IGNORE INTO reload_files(path) VALUES(?1)");
        for (const auto& source : sources) file.run(utf8(source.file));
        for (const auto& source : library) file.run(utf8(source.file));
    }
    {
        Statement declare(db, "INSERT OR IGNORE INTO reload_declared(path,module_name,from_library) "
                              "VALUES(?1,?2,?3)");
        for (const auto& declaration : declarations) {
            const auto path = utf8(declaration.file);
            for (const auto& name : declaration.modules) {
                declare.run(path, name, declaration.from_library ? Id(1) : Id(0));
            }
        }
    }
    // A `-v` file is admitted per file: admitting it indexed all declarations
    // its text had. Those paths are captured before the old rows are dropped.
    sql(db, R"sql(
INSERT INTO reload_admitted(path)
SELECT DISTINCT f.path
FROM module_declarations d JOIN source_files f ON f.id = d.file_id
WHERE d.from_library = 1
)sql");
    // Proven names are the ones an earlier reload or startup scan indexed plus
    // the ones a previous reload already carried as proof. A module is removed
    // when it is proven and no ordinary or `-v` text in the reloaded list
    // declares the name any more. Matching by name rather than by the publishing
    // file matters when the declaration moved earlier: the module row keeps the
    // file it was last published from, which may already have left the list. A
    // module no index row ever proved (one only a header produced) is never a
    // candidate, and a name still declared anywhere keeps its data. Layouts and
    // source files are not in the cascade.
    sql(db, R"sql(
INSERT INTO reload_proven(name)
SELECT module_name FROM module_declarations
UNION
SELECT name FROM reload_proof
)sql");
    sql(db, R"sql(
INSERT INTO reload_gone(name)
SELECT p.name
FROM reload_proven p JOIN modules m ON m.name = p.name
WHERE NOT EXISTS (SELECT 1 FROM reload_declared n WHERE n.module_name = p.name)
)sql");
    sql(db, "DELETE FROM modules WHERE name IN (SELECT name FROM reload_gone)");
    sql(db, "DELETE FROM module_declarations");
    {
        // The snapshots are the new project files; their mtimes are current.
        Statement upsert(db, R"sql(
INSERT INTO source_files(path,mtime) VALUES(?1,?2)
ON CONFLICT(path) DO UPDATE SET mtime = excluded.mtime
)sql");
        for (const auto& source : sources) {
            upsert.run(utf8(source.file), source.mtime.time_since_epoch().count());
        }
        for (const auto& source : library) {
            upsert.run(utf8(source.file), source.mtime.time_since_epoch().count());
        }
    }
    sql(db, R"sql(
INSERT INTO module_declarations(file_id,module_name,from_library)
SELECT f.id,n.module_name,0
FROM reload_declared n JOIN source_files f ON f.path = n.path
WHERE n.from_library = 0
ON CONFLICT(module_name,file_id) DO UPDATE SET from_library = 0
)sql");
    sql(db, R"sql(
INSERT INTO module_declarations(file_id,module_name,from_library)
SELECT f.id,n.module_name,1
FROM reload_declared n JOIN source_files f ON f.path = n.path
WHERE n.from_library = 1
  AND n.path IN (SELECT path FROM reload_admitted)
ON CONFLICT(module_name,file_id) DO NOTHING
)sql");
    // A proof ends when its module was removed, no longer exists or has a real
    // index row again (ordinary or admitted `-v`). A proven module that is still
    // declared but has no index row keeps its proof for the next reload, so an
    // unadmitted `-v` can hold the module while its declaration stays out of the
    // index.
    sql(db, R"sql(
DELETE FROM reload_proof
WHERE name IN (SELECT name FROM reload_gone)
   OR NOT EXISTS (SELECT 1 FROM modules m WHERE m.name = reload_proof.name)
   OR EXISTS (SELECT 1 FROM module_declarations d WHERE d.module_name = reload_proof.name)
)sql");
    sql(db, R"sql(
INSERT OR IGNORE INTO reload_proof(name)
SELECT p.name
FROM reload_proven p JOIN modules m ON m.name = p.name
WHERE EXISTS (SELECT 1 FROM reload_declared n WHERE n.module_name = p.name)
  AND NOT EXISTS (SELECT 1 FROM module_declarations d WHERE d.module_name = p.name)
)sql");
    // A different configuration makes every recorded mtime meaningless for
    // freshness; the module rows stay and re-analyse on their next request.
    std::string stored;
    {
        Statement query(db, "SELECT configuration FROM analysis_config WHERE id = 1");
        if (query.next()) stored = query.text(0);
    }
    if (stored != configuration) {
        sql(db, "DELETE FROM module_inputs");
        Statement replace(db, R"sql(
INSERT INTO analysis_config(id,configuration) VALUES(1,?1)
ON CONFLICT(id) DO UPDATE SET configuration = excluded.configuration
)sql");
        replace.run(configuration);
    }
    // Source files that left the project and that no surviving analysis row
    // still references are no longer part of the library. Referenced files,
    // including headers a kept module points into, stay.
    sql(db, R"sql(
DELETE FROM source_files
WHERE path NOT IN (SELECT path FROM reload_files)
  AND NOT EXISTS (SELECT 1 FROM modules m WHERE m.file_id = source_files.id)
  AND NOT EXISTS (SELECT 1 FROM module_inputs i WHERE i.file_id = source_files.id)
  AND NOT EXISTS (SELECT 1 FROM instances i WHERE i.file_id = source_files.id)
  AND NOT EXISTS (SELECT 1 FROM functional_blocks b WHERE b.file_id = source_files.id)
  AND NOT EXISTS (SELECT 1 FROM nets n WHERE n.file_id = source_files.id)
  AND NOT EXISTS (SELECT 1 FROM module_ports p WHERE p.file_id = source_files.id)
  AND NOT EXISTS (SELECT 1 FROM module_declarations d WHERE d.file_id = source_files.id)
)sql");
    sql(db, "DROP TABLE reload_files; DROP TABLE reload_declared; "
            "DROP TABLE reload_admitted; DROP TABLE reload_gone; DROP TABLE reload_proven");
    write.commit();
}

Storage::VariantState Storage::variant_state(const std::string& name,
                                             const std::map<std::string, std::string>& parameters) const {
    // variant() throws QueryError for an unknown parameter name, exactly as a
    // query does, so a freshness check rejects the same requests as a read.
    const auto id = variant(name, parameters);
    if (!id) return VariantState::absent;
    return inputs_current(id) ? VariantState::current : VariantState::stale;
}

bool Storage::inputs_current(Id module) const {
    // A variant the publish did not record inputs for cannot be trusted; only an
    // interrupted or foreign database has one.
    Statement query(db_.get(), R"sql(
SELECT f.path,i.mtime FROM module_inputs i JOIN source_files f ON f.id = i.file_id
WHERE i.module_id = ?1
)sql");
    query.bind(module);
    bool recorded = false;
    while (query.next()) {
        recorded = true;
        std::error_code error;
        const auto mtime = std::filesystem::last_write_time(path_from_utf8(query.text(0)), error);
        if (error || mtime.time_since_epoch().count() != query.number(1)) return false;
    }
    return recorded;
}

std::filesystem::path Storage::declaration_file(const std::string& name) const {
    Statement query(db_.get(), R"sql(
SELECT f.path FROM module_declarations d JOIN source_files f ON f.id = d.file_id
WHERE d.module_name = ?1 ORDER BY f.path LIMIT 1
)sql");
    query.bind(name);
    return query.next() ? path_from_utf8(query.text(0)) : std::filesystem::path{};
}

std::filesystem::path Storage::published_source_file(const std::string& name) const {
    // The default variant comes first; this is only a last-resort locator for
    // a module declared in a header, never a source query.
    Statement query(db_.get(), R"sql(
SELECT f.path FROM modules m JOIN source_files f ON f.id = m.file_id
WHERE m.name = ?1 ORDER BY m.is_default DESC, m.id LIMIT 1
)sql");
    query.bind(name);
    return query.next() ? path_from_utf8(query.text(0)) : std::filesystem::path{};
}

json Storage::instance_source(const std::string& module, const std::string& instance,
                              const std::map<std::string, std::string>& parameters) const {
    const auto id = variant(module, parameters);
    if (!id) return nullptr;
    Statement query(db_.get(), R"sql(
SELECT f.path,i.start_line,i.end_line FROM instances i
JOIN source_files f ON f.id = i.file_id
WHERE i.module_id = ?1 AND i.name = ?2
)sql");
    query.bind(id, instance);
    return query.next() ? range(query) : json(nullptr);
}

json Storage::port_source(const std::string& module, const std::string& port,
                          const std::map<std::string, std::string>& parameters) const {
    const auto id = variant(module, parameters);
    if (!id) return nullptr;
    Statement query(db_.get(), R"sql(
SELECT f.path,p.start_line,p.end_line FROM module_ports p
LEFT JOIN source_files f ON f.id = p.file_id
WHERE p.module_id = ?1 AND p.name = ?2
)sql");
    query.bind(id, port);
    return query.next() ? nullable_range(query, 0) : json(nullptr);
}

json Storage::net_source(const std::string& module, const std::string& net,
                         const std::map<std::string, std::string>& parameters) const {
    const auto id = variant(module, parameters);
    if (!id) return nullptr;
    Statement query(db_.get(), R"sql(
SELECT f.path,n.start_line,n.end_line FROM nets n
LEFT JOIN source_files f ON f.id = n.file_id
WHERE n.module_id = ?1 AND n.name = ?2
)sql");
    query.bind(id, net);
    return query.next() ? nullable_range(query, 0) : json(nullptr);
}

json Storage::block_source(const std::string& module, const std::string& block,
                           const std::map<std::string, std::string>& parameters) const {
    const auto id = variant(module, parameters);
    if (!id) return nullptr;
    Statement query(db_.get(), R"sql(
SELECT f.path,b.start_line,b.end_line FROM functional_blocks b
JOIN source_files f ON f.id = b.file_id
WHERE b.module_id = ?1 AND b.name = ?2
)sql");
    query.bind(id, block);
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
SELECT p.name,p.direction,n.bit_width,f.path,p.start_line,p.end_line FROM module_ports p
LEFT JOIN nets n ON n.id = p.net_id
LEFT JOIN source_files f ON f.id = p.file_id
WHERE p.module_id = ?1 ORDER BY p.rowid
)sql");
        query.bind(id);
        while (query.next()) {
            ports.push_back({{"name", query.text(0)}, {"direction", query.text(1)},
                             {"bit_width", query.nullable_number(2)},
                             {"source", nullable_range(query, 3)}});
        }
    }
    {
        Statement query(db, R"sql(
SELECT f.path,i.start_line,i.end_line,i.name,i.target_module_name,i.target_parameters
FROM instances i JOIN source_files f ON f.id = i.file_id
WHERE i.module_id = ?1 ORDER BY i.id
)sql");
        query.bind(id);
        while (query.next()) {
            instances.push_back({{"name", query.text(3)}, {"target", query.text(4)},
                                 {"parameters", parameter_json(query.text(5))},
                                 {"source", range(query)}});
        }
    }
    {
        Statement query(db, R"sql(
SELECT n.id,n.name,n.data_type,n.bit_width,f.path,n.start_line,n.end_line FROM nets n
LEFT JOIN source_files f ON f.id = n.file_id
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
                            {"endpoints", std::move(endpoints)},
                            {"bit_width", query.nullable_number(3)},
                            {"source", nullable_range(query, 4)}});
        }
    }
    json blocks = json::array(), domains = json::array();
    {
        Statement query(db, R"sql(
SELECT d.id,d.clock,d.edge,d.reset,d.reset_edge,d.reset_kind FROM clock_domains d
WHERE d.module_id = ?1 ORDER BY d.rowid
)sql");
        query.bind(id);
        while (query.next()) {
            domains.push_back({{"id", query.text(0)}, {"clock", query.text(1)}, {"edge", query.text(2)},
                               {"reset", query.nullable_text(3)}, {"reset_edge", query.nullable_text(4)},
                               {"reset_kind", query.nullable_text(5)}});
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
        // Enables keep their source order through ordinal, unlike row order.
        Statement enables(db, R"sql(
SELECT n.name FROM block_enables e JOIN nets n ON n.id = e.net_id
WHERE e.block_id = ?1 ORDER BY e.ordinal
)sql");
        query.bind(id);
        while (query.next()) {
            json block_accesses = json::array();
            accesses.bind(query.number(3));
            while (accesses.next()) {
                block_accesses.push_back({{"net", accesses.text(0)}, {"role", accesses.text(1)}});
            }
            json block_enables = json::array();
            enables.bind(query.number(3));
            while (enables.next()) block_enables.push_back(enables.text(0));
            blocks.push_back({{"name", query.text(4)}, {"kind", query.text(5)}, {"source", range(query)},
                              {"domain_id", query.nullable_text(6)}, {"enables", std::move(block_enables)},
                              {"accesses", std::move(block_accesses)}});
        }
    }
    read.commit();
    return {{"name", name}, {"parameters", std::move(module_parameters)}, {"source", std::move(source)},
            {"ports", std::move(ports)}, {"instances", std::move(instances)}, {"nets", std::move(nets)},
            {"blocks", std::move(blocks)}, {"domains", std::move(domains)},
            {"logic_blocks", logic_block_rows(id)}, {"layout", layout_document(id)}};
}

json Storage::layout_document(Id module) const {
    // module_layouts has no foreign key, so the row is looked up by the owning
    // variant's (name, canonical parameters) key rather than by module id. A
    // missing row is the normal "no layout yet" state and reads as null; the
    // CHECK constraint keeps a stored value a JSON object. module is the id
    // resolved by variant(), so a missing modules row is an internal error.
    const auto key = variant_key(db_.get(), module);
    Statement query(db_.get(), "SELECT layout_json FROM module_layouts WHERE module_name = ?1 AND parameters = ?2");
    query.bind(key.name, key.parameters);
    if (!query.next()) return nullptr;
    auto parsed = json::parse(query.text(0), nullptr, false);
    return parsed.is_object() ? parsed : json(nullptr);
}

nlohmann::json Storage::layout(const std::string& name,
                               const std::map<std::string, std::string>& parameters) const {
    const auto id = variant(name, parameters);
    if (!id) throw RequestError(RequestError::Kind::not_found, "module variant not found: " + name);
    return layout_document(id);
}

void Storage::write_layout(const std::string& module, const std::map<std::string, std::string>& parameters,
                           const json& document) {
    // A document is opaque: the backend only requires a JSON object, and stores
    // its dump() text verbatim. Any other value is a client error.
    if (!document.is_object()) {
        throw RequestError(RequestError::Kind::invalid, "layout document must be a JSON object or null");
    }
    Transaction write(db_.get(), "BEGIN IMMEDIATE");
    const auto module_id = variant(module, parameters);
    if (!module_id) throw RequestError(RequestError::Kind::not_found, "module variant not found: " + module);
    Statement upsert(db_.get(), R"sql(
INSERT INTO module_layouts(module_name,parameters,layout_json,updated_at)
VALUES(?1,?2,?3,CAST(strftime('%s','now') AS INTEGER))
ON CONFLICT(module_name,parameters) DO UPDATE
SET layout_json = excluded.layout_json, updated_at = excluded.updated_at
)sql");
    // The row is keyed by the variant's stored name and parameters text, never
    // by its module id, so it survives the row churn a republish causes. The
    // key is read once into locals: two calls in one argument list would each
    // open a statement and their evaluation order is unspecified.
    const auto key = variant_key(db_.get(), module_id);
    upsert.insert(key.name, key.parameters, document.dump());
    write.commit();
}

void Storage::clear_layout(const std::string& module, const std::map<std::string, std::string>& parameters) {
    Transaction write(db_.get(), "BEGIN IMMEDIATE");
    const auto module_id = variant(module, parameters);
    if (!module_id) throw RequestError(RequestError::Kind::not_found, "module variant not found: " + module);
    Statement remove(db_.get(), "DELETE FROM module_layouts WHERE module_name = ?1 AND parameters = ?2");
    const auto key = variant_key(db_.get(), module_id);
    remove.insert(key.name, key.parameters);
    write.commit();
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

Storage::Id Storage::owner_of(const std::string& kind, Id member) const {
    Statement query(db_.get(),
                    "SELECT logic_block_id FROM logic_block_members WHERE kind = ?1 AND member_id = ?2");
    query.bind(kind, member);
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
) FROM logic_blocks b
WHERE b.module_id = ?1 ORDER BY b.id
)sql");
        query.bind(module);
        while (query.next()) {
            rows.push_back({{"id", query.number(0)}, {"name", query.text(1)},
                            {"parent_id", query.nullable_number(2)}, {"members", json::array()}});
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
        if (key != "name" && key != "parent" && key != "members") {
            throw RequestError(RequestError::Kind::invalid, "unknown logic block field: " + key);
        }
        keys.insert(key);
    }
    if (!keys.count("name") || !body["name"].is_string() || body["name"].get<std::string>().empty()) {
        throw RequestError(RequestError::Kind::invalid, "logic block name must be a nonempty string");
    }
    const auto declared = body.contains("members") ? parse_members(body["members"])
                                                   : std::vector<std::pair<std::string, std::string>>{};
    const auto& name = body["name"].get_ref<const std::string&>();
    Transaction write(db_.get(), "BEGIN IMMEDIATE");
    const auto module_id = variant(module, parameters);
    if (!module_id) {
        throw RequestError(RequestError::Kind::not_found, "module variant not found: " + module);
    }
    const auto parent = body.contains("parent") ? parent_id(module_id, body["parent"]) : 0;
    if (logic_block_by_name(module_id, name)) {
        throw RequestError(RequestError::Kind::conflict, "logic block already exists: " + name);
    }
    Statement insert(db_.get(), "INSERT INTO logic_blocks(module_id,name) VALUES(?1,?2)");
    const auto id = insert.insert(module_id, name);
    set_parent(id, parent);
    std::set<std::pair<std::string, Id>> seen;
    std::vector<std::pair<std::string, Id>> members;
    for (const auto& [kind, member_name] : declared) {
        Id member_key;
        if (kind == "logic_block") {
            member_key = logic_block_by_name(module_id, member_name);
            if (!member_key) {
                throw RequestError(RequestError::Kind::invalid, "unknown logic block member: " + member_name);
            }
            for (auto walk = id; walk; walk = parent_of(walk)) {
                if (walk == member_key) {
                    throw RequestError(RequestError::Kind::invalid,
                                       "a logic block cannot own itself or an ancestor: " + member_name);
                }
            }
        } else {
            member_key = member_id(module_id, kind, member_name);
            if (!member_key) {
                throw RequestError(RequestError::Kind::invalid, "unknown " + kind + " member: " + member_name);
            }
        }
        if (!seen.emplace(kind, member_key).second) {
            throw RequestError(RequestError::Kind::invalid, "duplicate member: " + member_name);
        }
        if (owner_of(kind, member_key) != parent) {
            throw RequestError(RequestError::Kind::invalid,
                               "member is owned by another logic block: " + member_name);
        }
        members.emplace_back(kind, member_key);
    }
    if (!members.empty()) {
        Statement detach(db_.get(),
                         "DELETE FROM logic_block_members WHERE logic_block_id = ?1 AND kind = ?2 AND member_id = ?3");
        Statement attach(db_.get(),
                         "INSERT INTO logic_block_members(logic_block_id,kind,member_id) VALUES(?1,?2,?3)");
        for (const auto& [kind, member_key] : members) {
            if (parent) detach.run(parent, kind, member_key);
            attach.insert(id, kind, member_key);
        }
    }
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
        if (key != "name" && key != "parent") {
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
        if (parent == id) {
            throw RequestError(RequestError::Kind::invalid, "a logic block cannot be its own parent");
        }
        const auto owner = parent_of(id);
        if (parent != owner) {
            for (auto walk = parent; walk; walk = parent_of(walk)) {
                if (walk == id) {
                    throw RequestError(RequestError::Kind::invalid, "logic block parent would form a cycle");
                }
            }
            const auto lift = owner != 0 && parent == parent_of(owner);
            const auto join = parent != 0 && parent_of(parent) == owner;
            if (!lift && !join) {
                throw RequestError(RequestError::Kind::invalid,
                                   "logic block cannot move across hierarchy levels");
            }
            set_parent(id, parent);
        }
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
    // Every direct member moves up to the deleted block's parent; a top-level
    // block's members become unowned. The row naming the deleted block as a
    // member is removed explicitly because member_id is a polymorphic reference.
    if (parent) {
        Statement promote(db_.get(),
                          "UPDATE logic_block_members SET logic_block_id = ?1 WHERE logic_block_id = ?2");
        promote.run(parent, id);
    } else {
        Statement clear(db_.get(), "DELETE FROM logic_block_members WHERE logic_block_id = ?1");
        clear.run(id);
    }
    Statement detach(db_.get(),
                     "DELETE FROM logic_block_members WHERE kind = 'logic_block' AND member_id = ?1");
    detach.run(id);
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
    const auto declared = parse_members(body["members"]);
    Transaction write(db_.get(), "BEGIN IMMEDIATE");
    const auto module_id = variant(module, parameters);
    if (!module_id) throw RequestError(RequestError::Kind::not_found, "module variant not found: " + module);
    const auto id = logic_block_id(module_id, block);
    if (!id) throw RequestError(RequestError::Kind::not_found, "logic block not found: " + block);
    const auto parent = parent_of(id);
    std::set<std::pair<std::string, Id>> seen;
    std::set<std::pair<std::string, Id>> members;
    std::vector<std::pair<std::string, Id>> ordered;
    for (const auto& [kind, name] : declared) {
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
        if (!seen.emplace(kind, member_key).second) {
            throw RequestError(RequestError::Kind::invalid, "duplicate member: " + name);
        }
        // A member is either already owned here or comes from this block's
        // parent; any other owner is a cross-level transfer and is rejected.
        const auto owner = owner_of(kind, member_key);
        if (owner != id && owner != parent) {
            throw RequestError(RequestError::Kind::invalid,
                               "member is owned by another logic block: " + name);
        }
        members.emplace(kind, member_key);
        ordered.emplace_back(kind, member_key);
    }
    std::set<std::pair<std::string, Id>> current;
    {
        Statement query(db_.get(), "SELECT kind,member_id FROM logic_block_members WHERE logic_block_id = ?1");
        query.bind(id);
        while (query.next()) current.emplace(query.text(0), query.number(1));
    }
    Statement remove(db_.get(),
                     "DELETE FROM logic_block_members WHERE logic_block_id = ?1 AND kind = ?2 AND member_id = ?3");
    Statement attach(db_.get(),
                     "INSERT INTO logic_block_members(logic_block_id,kind,member_id) VALUES(?1,?2,?3)");
    for (const auto& [kind, member_key] : current) {
        if (members.count({kind, member_key})) continue;
        remove.run(id, kind, member_key);
        if (parent) attach.insert(parent, kind, member_key);
    }
    for (const auto& [kind, member_key] : ordered) {
        if (current.count({kind, member_key})) continue;
        if (parent) remove.run(parent, kind, member_key);
        attach.insert(id, kind, member_key);
    }
    write.commit();
}

}  // namespace live_schematic
