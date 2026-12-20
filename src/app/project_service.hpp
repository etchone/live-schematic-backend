#pragma once

#include "analysis/project.hpp"
#include "project/filelist.hpp"
#include "storage/storage.hpp"

#include <filesystem>
#include <map>
#include <memory>
#include <mutex>
#include <set>
#include <string>
#include <vector>

namespace live_schematic {

class ProjectService {
public:
    ProjectService(std::filesystem::path filelist, std::filesystem::path database);

    // Re-reads every ordinary source the file list loaded, rebuilds the ordinary
    // declaration index exactly and removes the modules a rescan proves gone.
    // The `-v` files and the file list are not re-read: a change to either waits
    // for the next start. All of it is one transaction, and the in-memory
    // snapshots switch only after it commits, so a failed rescan (422 for an
    // unreadable source, 500 for a failed write) leaves the service exactly as
    // it was and keeps serving the committed graphs. A file that is missing is
    // zero declarations rather than a failure; one that exists and cannot be
    // read is the 422.
    void rescan();

    // Re-reads the root and every nested `-f` file list from disk. Only a change
    // to the effective configuration (include directories, defines, ordinary
    // sources and `-v` files, each in order) counts: an equivalent rewrite of
    // the list answers false and touches nothing. On a change, the new source
    // and `-v` snapshots and their declarations are read and scanned inside the
    // lock before any write, then installed by one Storage::reload transaction;
    // the in-memory snapshots switch only after it commits, so a read failure
    // (422), a SQLite failure (500) or any other error leaves both the database
    // and the served state exactly as they were. Nothing is elaborated here.
    // Returns whether the effective configuration changed.
    bool reload();

    nlohmann::json module(const std::string& name,
                          const std::map<std::string, std::string>& parameters = {});
    nlohmann::json module_source(const std::string& name,
                                 const std::map<std::string, std::string>& parameters = {});
    nlohmann::json instance_source(const std::string& module, const std::string& instance,
                                   const std::map<std::string, std::string>& parameters = {});
    nlohmann::json port_source(const std::string& module, const std::string& port,
                               const std::map<std::string, std::string>& parameters = {});
    nlohmann::json net_source(const std::string& module, const std::string& net,
                              const std::map<std::string, std::string>& parameters = {});
    nlohmann::json block_source(const std::string& module, const std::string& block,
                                const std::map<std::string, std::string>& parameters = {});
    nlohmann::json logic_blocks(const std::string& module,
                                const std::map<std::string, std::string>& parameters = {});
    nlohmann::json create_logic_block(const std::string& module,
                                      const std::map<std::string, std::string>& parameters,
                                      const nlohmann::json& body);
    void update_logic_block(const std::string& module,
                            const std::map<std::string, std::string>& parameters,
                            const std::string& block, const nlohmann::json& body);
    void delete_logic_block(const std::string& module,
                            const std::map<std::string, std::string>& parameters,
                            const std::string& block);
    void set_logic_block_members(const std::string& module,
                                 const std::map<std::string, std::string>& parameters,
                                 const std::string& block, const nlohmann::json& body);
    // One opaque canvas document per module parameter variant. get_layout reads
    // it (null when the variant has none) and returns null for an unknown
    // module or variant; put_layout replaces the whole document or, when the
    // body is null, deletes it. See Storage::layout.
    // Throws QueryError for an unknown parameter name and RequestError::not_found
    // for an unknown module or variant, exactly as a module query does; a
    // variant without a document returns json null rather than throwing.
    nlohmann::json get_layout(const std::string& module,
                              const std::map<std::string, std::string>& parameters);
    // Throws QueryError for an unknown parameter name, RequestError::not_found
    // for an unknown module or variant, and RequestError::invalid for a body
    // that is neither an object nor null.
    void put_layout(const std::string& module, const std::map<std::string, std::string>& parameters,
                    const nlohmann::json& body);

private:
    // Every module-scoped request calls this first. It serves from the library
    // when the variant is current (no write happens on that path) and otherwise
    // parses the requested module as the top. An unreadable or unelaboratable
    // project throws AnalysisError, which the REST layer maps to 422; an unknown
    // module or parameter combination throws RequestError::not_found (404).
    void ensure_published(const std::string& name,
                          const std::map<std::string, std::string>& parameters);
    // Elaborates `name` as the top, admitting the `-v` files its closure reaches,
    // and publishes the variants and their input files in one transaction.
    void parse(const std::string& name);
    // The declaration file a parse must admit: the index first, then the
    // in-memory `-v` texts, then the published row's source, because a module
    // declared in a header never reaches the index. Empty when all three miss.
    std::filesystem::path locate(const std::string& name) const;
    // Re-reads a source from disk when its mtime moved since the cached snapshot.
    static void refresh(SourceSnapshot& snapshot);

    std::filesystem::path filelist_path_;
    Filelist filelist_;
    std::vector<SourceSnapshot> sources_;  // ordinary design units, in file-list order
    std::vector<SourceSnapshot> library_;  // `-v` files, parsed only when a closure reaches them
    std::unique_ptr<Storage> storage_;
    mutable std::mutex mutex_;
};

}  // namespace live_schematic
