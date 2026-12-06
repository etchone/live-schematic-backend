-- Version 4 schema and layouts from a project imported before logic blocks.
-- The test copies this fixture, then checks that opening it migrates to
-- user_version 5 in the publish transaction and keeps the existing layouts.
PRAGMA foreign_keys = ON;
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
CREATE INDEX instances_target ON instances(target_module_name);
CREATE INDEX endpoints_net ON net_endpoints(net_id);
CREATE INDEX endpoints_instance ON net_endpoints(instance_id);
CREATE INDEX block_accesses_net ON block_accesses(net_id);
INSERT INTO source_files(id, path, mtime) VALUES (1, 'signals.sv', 0);
INSERT INTO modules(id, name, parameters, is_default, file_id, start_line, end_line) VALUES
    (1, 'sink', '{}', 1, 1, 1, 2), (2, 'signals', '{}', 1, 1, 4, 10);
INSERT INTO instances(id, module_id, name, kind, target_module_name, target_module_id, file_id,
                      start_line, end_line, layout_json) VALUES
    (1, 2, 'u_sink', 'module', 'sink', 1, 1, 9, 9, '{"x":17,"y":29}');
INSERT INTO nets(id, module_id, name, data_type, layout_json) VALUES
    (1, 2, 'a', 'wire', '{"points":[[1,2],[3,4]]}');
INSERT INTO module_ports VALUES (2, 'a', 'output', 1);
INSERT INTO net_endpoints VALUES (1, 1, 1, 'd', 'consumer');
PRAGMA user_version = 4;
