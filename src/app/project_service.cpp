#include "project_service.hpp"

#include "project/module_scan.hpp"

#include <algorithm>
#include <set>
#include <string_view>
#include <utility>

namespace live_schematic {
namespace fs = std::filesystem;

namespace {

// The analysis is a function of the include environment and the exact file
// sets, not only of file contents: the same text yields another graph under
// other macros, and both `+define+` (a later value wins) and `+incdir+` (the
// first matching header wins) are order sensitive. The five lists are therefore
// serialized in their original order, never sorted; a separator keeps the
// sections unambiguous. The whole text is compared byte for byte, not a digest:
// a digest can collide, which would serve a graph computed under another macro
// environment, and a runtime hash such as std::hash is implementation defined,
// so another standard library or compiler would invalidate the library once for
// no reason. The payload is only paths and macro definitions, a few kilobytes at
// most, which is nothing to compare or store.
std::string analysis_configuration(const Filelist& filelist) {
    std::string text;
    for (const auto& dir : filelist.include_dirs) {
        text += dir.generic_string();
        text.push_back('\0');
    }
    text.push_back('\n');
    for (const auto& define : filelist.defines) {
        text += define;
        text.push_back('\0');
    }
    text.push_back('\n');
    for (const auto& undefine : filelist.undefines) {
        text += undefine;
        text.push_back('\0');
    }
    text.push_back('\n');
    for (const auto& source : filelist.sources) {
        text += source.generic_string();
        text.push_back('\0');
    }
    text.push_back('\n');
    for (const auto& source : filelist.library_sources) {
        text += source.generic_string();
        text.push_back('\0');
    }
    return text;
}

}  // namespace

ProjectService::ProjectService(fs::path filelist, fs::path database)
    : filelist_path_(std::move(filelist)), filelist_(load_project_filelist(filelist_path_)) {
    // Start-up reads every source and scans the ordinary ones for declarations;
    // it elaborates nothing, so a project whose RTL does not elaborate still
    // starts and fails only on an input it cannot read.
    std::vector<SourceDeclaration> declarations;
    declarations.reserve(filelist_.sources.size());
    for (const auto& file : filelist_.sources) {
        sources_.push_back(read_source_snapshot(file));
        declarations.push_back({file, module_declarations(sources_.back().text), false});
    }
    // `-v` files are held in memory for the -v lookup, but their snapshots and
    // declarations are written only when a request closure admits them.
    for (const auto& file : filelist_.library_sources) library_.push_back(read_source_snapshot(file));
    storage_ = std::make_unique<Storage>(database);
    // The empty module list is the start-up publish: schema, source snapshots and
    // declaration index only. Module rows from earlier runs are kept as they are.
    storage_->publish(sources_, declarations, {});
    // A different include environment or file set invalidates the recorded
    // freshness, so the next request for a variant analyses it again; the
    // accumulated module rows are kept.
    storage_->set_configuration(analysis_configuration(filelist_));
}

void ProjectService::rescan() {
    std::lock_guard lock(mutex_);
    // Every ordinary file the file list loaded is read again, whatever its
    // mtime says: the index is an image of what the files declare now, not a
    // delta. A file that is gone declares nothing and is not a failure, because
    // a module may still be defined by a header or a macro branch, which is why
    // removal needs the old ordinary declaration below and not only a fresh
    // scan. A file that exists and cannot be read aborts the rescan before
    // anything is written (422).
    std::set<fs::path> changed;
    // A file that is gone must not be admitted later as a `-v` file: it is no
    // longer part of the project, and a stale library snapshot would fail the
    // very requests the rescan just made analysable again.
    std::set<fs::path> gone;
    std::vector<SourceSnapshot> design;
    std::vector<SourceDeclaration> ordinary;
    design.reserve(filelist_.sources.size());
    ordinary.reserve(filelist_.sources.size());
    for (const auto& file : filelist_.sources) {
        // fs::exists clears the error for a path it can prove absent, so this
        // separates "the file is gone" from "the filesystem cannot answer":
        // only the latter is a read failure.
        std::error_code error;
        if (!fs::exists(file, error)) {
            if (error) throw AnalysisError(file.string() + ":1: cannot read RTL source");
            gone.insert(file);
            ordinary.push_back({file, {}, false});
            continue;
        }
        auto fresh = read_source_snapshot(file);
        const auto cached = std::ranges::find_if(sources_, [&](const SourceSnapshot& item) {
            return item.file == file;
        });
        // A text that differs from the cached one expires every variant computed
        // from it even behind an unchanged mtime; so does a file that is back
        // after a rescan dropped it, whose old text is no longer known.
        if (cached == sources_.end() || cached->text != fresh.text) changed.insert(file);
        ordinary.push_back({file, module_declarations(fresh.text), false});
        design.push_back(std::move(fresh));
    }
    // The library texts are not re-read and not parsed: they are held as read at
    // start-up, and a name one of them still declares is untouched. A library
    // file that shares its path with an ordinary file that is gone declares
    // nothing either way, or its stale text would fail the very requests the
    // rescan made analysable again; the change itself waits for the commit.
    std::set<std::string> library;
    for (const auto& snapshot : library_) {
        if (gone.contains(snapshot.file)) continue;
        const auto names = module_declarations(snapshot.text);
        library.insert(names.begin(), names.end());
    }
    // Declarations this rescan saw for the first time are what the fast path
    // cannot know about: a published instance may name one without a bound
    // variant because it did not exist when its owner was analysed. The storage
    // compares the rebuilt index against the old one inside the same
    // transaction, so this needs no set of its own.
    storage_->rescan(ordinary, library, changed);
    std::erase_if(library_, [&](const SourceSnapshot& snapshot) { return gone.contains(snapshot.file); });
    sources_ = std::move(design);
}

bool ProjectService::reload() {
    std::lock_guard lock(mutex_);
    // A missing or malformed file list is the request's project input, exactly
    // like an unreadable source: report it as 422 instead of a server error.
    Filelist candidate;
    try {
        candidate = load_project_filelist(filelist_path_);
    } catch (const std::runtime_error& error) {
        throw AnalysisError(error.what());
    }
    // The effective configuration is the include environment and exact file
    // sets in original order. An equivalent rewrite of the list (other spacing,
    // `-D` instead of `+define+`, comments) changes none of them, so it neither
    // touches the database nor expires a single variant.
    const auto configuration = analysis_configuration(candidate);
    if (configuration == analysis_configuration(filelist_)) return false;
    // Read the whole new state before writing anything. A source that exists
    // but cannot be read throws AnalysisError here, before the lock is released
    // or the database is touched.
    std::vector<SourceSnapshot> design;
    std::vector<SourceDeclaration> declarations;
    design.reserve(candidate.sources.size());
    declarations.reserve(candidate.sources.size() + candidate.library_sources.size());
    for (const auto& file : candidate.sources) {
        design.push_back(read_source_snapshot(file));
        declarations.push_back({file, module_declarations(design.back().text), false});
    }
    std::vector<SourceSnapshot> library;
    library.reserve(candidate.library_sources.size());
    for (const auto& file : candidate.library_sources) {
        library.push_back(read_source_snapshot(file));
        declarations.push_back({file, module_declarations(library.back().text), true});
    }
    // One transaction installs the configuration, index, library cleanup and
    // cache expiry. Any failure throws before the in-memory state changes.
    storage_->reload(configuration, design, library, declarations);
    // Commit happened: no operation below can throw. Swap rather than assign so
    // the served state switches atomically even with an allocation-free path.
    filelist_.sources.swap(candidate.sources);
    filelist_.include_dirs.swap(candidate.include_dirs);
    filelist_.defines.swap(candidate.defines);
    filelist_.undefines.swap(candidate.undefines);
    filelist_.library_sources.swap(candidate.library_sources);
    sources_.swap(design);
    library_.swap(library);
    return true;
}

void ProjectService::ensure_published(const std::string& name,
                                      const std::map<std::string, std::string>& parameters) {
    using State = Storage::VariantState;
    const auto state = storage_->variant_state(name, parameters);
    if (state == State::current) return;
    // A current default view proves the module's default closure is already
    // published, because every successful parse publishes it. A top is always
    // elaborated with its own default parameters (Slang's top API takes no
    // overrides), so a reparse would produce exactly that closure again: a
    // combination it does not contain is a 404 that is not retried (D2 ②).
    if (state == State::absent && !parameters.empty() &&
        storage_->variant_state(name, {}) == State::current) {
        throw RequestError(RequestError::Kind::not_found, "module variant not found: " + name);
    }
    // Everything else needs a parse. locate() reports a module that is unknown to
    // the index, the `-v` texts and the library as 404. A located but unreadable
    // or unelaboratable project surfaces as AnalysisError, i.e. 422; that is also
    // what a stale index row returns after its module was deleted from the file,
    // since parsing the file then fails. Only a rescan can turn it back into 404.
    parse(name);
    // The closure of a top is deterministic, so a combination the reparse did
    // not reproduce is a 404, not a stale answer. That covers a variant that
    // stopped being produced (its row and old module_inputs are kept until the
    // rescan node prunes it, contract 5.4) as well as a variant that is still
    // stale because the reparse refreshed another variant only: an old graph is
    // never served.
    if (storage_->variant_state(name, parameters) != State::current) {
        throw RequestError(RequestError::Kind::not_found, "module variant not found: " + name);
    }
}

void ProjectService::parse(const std::string& name) {
    const auto top = locate(name);
    if (top.empty()) throw RequestError(RequestError::Kind::not_found, "module not found: " + name);
    // Parsing is the only path that reads the disk again, so it is also where a
    // changed file becomes visible.
    for (auto& snapshot : sources_) refresh(snapshot);
    std::vector<SourceSnapshot> design = sources_;
    std::set<fs::path> admitted;
    for (const auto& snapshot : sources_) admitted.insert(snapshot.file);
    std::set<fs::path> library_files;
    // A `-v` file joins the design only when the closure reaches a module it
    // declares. The top's own file is admitted first.
    const auto admit = [&](const fs::path& file) {
        if (!admitted.insert(file).second) return false;
        const auto found = std::ranges::find_if(library_, [&](const SourceSnapshot& item) {
            return item.file == file;
        });
        if (found == library_.end()) return false;  // not a `-v` file: already a design unit
        refresh(*found);
        design.push_back(*found);
        library_files.insert(file);
        return true;
    };
    admit(top);
    // Admit `-v` files until the closure closes: an unknown instantiated module
    // may be declared in a library file that is not part of the design yet.
    AnalysisResult analysis;
    for (;;) {
        try {
            analysis = analyze_project(design, name, filelist_.include_dirs, filelist_.defines,
                                       filelist_.undefines);
        } catch (const AnalysisError& error) {
            // A top whose declaration was removed fails Slang only by name
            // ("'leaf' is not a valid top-level module"), so name the located
            // file the 422 is about unless the diagnostic already does.
            const auto located = top.string();
            if (std::string_view(error.what()).find(located) != std::string_view::npos) throw;
            throw AnalysisError(located + ": " + error.what());
        }
        std::set<std::string> published;
        for (const auto& module : analysis.modules) published.insert(module.name);
        bool added = false;
        for (const auto& module : analysis.modules) {
            for (const auto& instance : module.instances) {
                if (instance.target.empty() || published.contains(instance.target)) continue;
                const auto file = locate(instance.target);
                if (!file.empty() && admit(file)) added = true;
            }
        }
        if (!added) break;
    }
    // Complete each variant's dependency record: the analysis reported the
    // variant's own source and include closure, and here the modules it
    // instantiates contribute theirs, transitively. An instance whose target is
    // not in the closure still depends on the file the index expects to declare
    // it, so a change that makes the module appear expires the parent too.
    using VariantKey = std::pair<std::string, std::map<std::string, std::string>>;
    const auto variant_key = [](const Module& module) {
        return VariantKey(module.name, module.parameters);
    };
    std::map<VariantKey, std::size_t> variants;
    std::map<VariantKey, std::set<fs::path>> inputs;
    std::set<fs::path> known_files;
    for (const auto& snapshot : design) known_files.insert(snapshot.file);
    for (const auto& snapshot : analysis.headers) known_files.insert(snapshot.file);
    for (std::size_t index = 0; index < analysis.modules.size(); ++index) {
        const auto& module = analysis.modules[index];
        variants.emplace(variant_key(module), index);
        inputs.emplace(variant_key(module), std::set<fs::path>(module.inputs.begin(), module.inputs.end()));
    }
    std::map<std::string, fs::path> located_files;
    for (bool changed = true; changed;) {
        changed = false;
        for (const auto& module : analysis.modules) {
            auto& files = inputs.at(variant_key(module));
            for (const auto& instance : module.instances) {
                if (instance.target.empty()) continue;
                std::vector<fs::path> required;
                const auto child = variants.find(VariantKey(instance.target, instance.parameters));
                if (child != variants.end()) {
                    const auto& nested = inputs.at(variant_key(analysis.modules[child->second]));
                    for (const auto& path : nested) required.push_back(path);
                } else {
                    auto found = located_files.find(instance.target);
                    if (found == located_files.end()) {
                        found = located_files.emplace(instance.target, locate(instance.target)).first;
                    }
                    // A located file the publish will not write cannot be
                    // recorded; it can only be one that is already unreadable.
                    if (known_files.contains(found->second)) required.push_back(found->second);
                }
                for (const auto& path : required) changed = files.insert(path).second || changed;
            }
        }
    }
    for (auto& module : analysis.modules) {
        const auto& files = inputs.at(variant_key(module));
        module.inputs.assign(files.begin(), files.end());
    }
    // Publish the exact design units that were parsed. headers are published as
    // source files because a graph may point into them, but only design units
    // declare modules, so headers never enter the index.
    std::vector<SourceDeclaration> declarations;
    declarations.reserve(design.size());
    for (const auto& snapshot : design) {
        declarations.push_back({snapshot.file, module_declarations(snapshot.text),
                                library_files.contains(snapshot.file)});
    }
    std::vector<SourceSnapshot> published = std::move(design);
    published.insert(published.end(), analysis.headers.begin(), analysis.headers.end());
    storage_->publish(published, declarations, analysis.modules);
}

fs::path ProjectService::locate(const std::string& name) const {
    if (auto indexed = storage_->declaration_file(name); !indexed.empty()) return indexed;
    // A `-v` file is indexed only after a closure admits it, so an unindexed
    // module is looked up in the library texts held since start-up; the first
    // path in order wins, matching the index's ordering.
    std::vector<const SourceSnapshot*> matches;
    for (const auto& snapshot : library_) {
        const auto declarations = module_declarations(snapshot.text);
        if (std::ranges::find(declarations, name) != declarations.end()) matches.push_back(&snapshot);
    }
    if (!matches.empty()) {
        std::ranges::sort(matches, [](const SourceSnapshot* a, const SourceSnapshot* b) {
            return a->file < b->file;
        });
        return matches.front()->file;
    }
    // A module declared in a header is never indexed. Its published row is the
    // last record that can locate it, and it keeps the module reparseable after
    // the header (or one of its includes) changed and the variant expired.
    return storage_->published_source_file(name);
}

void ProjectService::refresh(SourceSnapshot& snapshot) {
    std::error_code error;
    const auto mtime = std::filesystem::last_write_time(snapshot.file, error);
    if (!error && mtime == snapshot.mtime) return;
    // A missing or unreadable file is an analysis input error, not a 404.
    snapshot = read_source_snapshot(snapshot.file);
}

nlohmann::json ProjectService::module(const std::string& name,
                                      const std::map<std::string, std::string>& parameters) {
    std::lock_guard lock(mutex_);
    ensure_published(name, parameters);
    return storage_->module(name, parameters);
}

nlohmann::json ProjectService::module_source(const std::string& name,
                                             const std::map<std::string, std::string>& parameters) {
    std::lock_guard lock(mutex_);
    ensure_published(name, parameters);
    return storage_->module_source(name, parameters);
}

nlohmann::json ProjectService::instance_source(const std::string& module, const std::string& instance,
                                               const std::map<std::string, std::string>& parameters) {
    std::lock_guard lock(mutex_);
    ensure_published(module, parameters);
    return storage_->instance_source(module, instance, parameters);
}

nlohmann::json ProjectService::port_source(const std::string& module, const std::string& port,
                                           const std::map<std::string, std::string>& parameters) {
    std::lock_guard lock(mutex_);
    ensure_published(module, parameters);
    return storage_->port_source(module, port, parameters);
}

nlohmann::json ProjectService::net_source(const std::string& module, const std::string& net,
                                          const std::map<std::string, std::string>& parameters) {
    std::lock_guard lock(mutex_);
    ensure_published(module, parameters);
    return storage_->net_source(module, net, parameters);
}

nlohmann::json ProjectService::block_source(const std::string& module, const std::string& block,
                                            const std::map<std::string, std::string>& parameters) {
    std::lock_guard lock(mutex_);
    ensure_published(module, parameters);
    return storage_->block_source(module, block, parameters);
}

nlohmann::json ProjectService::logic_blocks(const std::string& module,
                                            const std::map<std::string, std::string>& parameters) {
    std::lock_guard lock(mutex_);
    ensure_published(module, parameters);
    return storage_->logic_blocks(module, parameters);
}

nlohmann::json ProjectService::create_logic_block(const std::string& module,
                                                  const std::map<std::string, std::string>& parameters,
                                                  const nlohmann::json& body) {
    std::lock_guard lock(mutex_);
    ensure_published(module, parameters);
    return storage_->create_logic_block(module, parameters, body);
}

void ProjectService::update_logic_block(const std::string& module,
                                        const std::map<std::string, std::string>& parameters,
                                        const std::string& block, const nlohmann::json& body) {
    std::lock_guard lock(mutex_);
    ensure_published(module, parameters);
    storage_->update_logic_block(module, parameters, block, body);
}

void ProjectService::delete_logic_block(const std::string& module,
                                        const std::map<std::string, std::string>& parameters,
                                        const std::string& block) {
    std::lock_guard lock(mutex_);
    ensure_published(module, parameters);
    storage_->delete_logic_block(module, parameters, block);
}

void ProjectService::set_logic_block_members(const std::string& module,
                                             const std::map<std::string, std::string>& parameters,
                                             const std::string& block, const nlohmann::json& body) {
    std::lock_guard lock(mutex_);
    ensure_published(module, parameters);
    storage_->set_logic_block_members(module, parameters, block, body);
}

nlohmann::json ProjectService::get_layout(const std::string& module,
                                          const std::map<std::string, std::string>& parameters) {
    std::lock_guard lock(mutex_);
    ensure_published(module, parameters);
    return storage_->layout(module, parameters);
}

void ProjectService::put_layout(const std::string& module, const std::map<std::string, std::string>& parameters,
                                const nlohmann::json& body) {
    std::lock_guard lock(mutex_);
    // The variant is resolved before the body is looked at, so clearing with a
    // null body still rejects an unknown module or variant. Only then does a
    // non-null body have to be the document itself, i.e. a JSON object.
    ensure_published(module, parameters);
    if (body.is_null()) storage_->clear_layout(module, parameters);
    else storage_->write_layout(module, parameters, body);
}

}  // namespace live_schematic
