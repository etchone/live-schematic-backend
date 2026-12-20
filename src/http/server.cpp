#include "http/server.hpp"
#include "app/project_service.hpp"
#include "project/filelist.hpp"

#include <cstddef>
#include <exception>
#include <iostream>
#include <map>
#include <pistache/listener.h>
#include <pistache/router.h>
#include <stdexcept>
#include <string>

namespace live_schematic {
namespace {

using namespace Pistache;
using nlohmann::json;

// Pistache parses requests and rejects an oversized one before any route runs.
// Its default 4096-byte cap cannot hold a canvas document, so the handler gets
// an explicit MiB-scale cap. The parser bounds the whole buffered request
// (headers plus body), so a body just under this value fits.
constexpr std::size_t max_request_bytes = 16 * 1024 * 1024;

Rest::Route::Result respond(Http::ResponseWriter& response, Http::Code code, const json& body) {
    response.send(code, body.dump(-1, ' ', false, json::error_handler_t::replace), MIME(Application, Json));
    return Rest::Route::Result::Ok;
}

int hex_digit(char value) {
    if (value >= '0' && value <= '9') return value - '0';
    if (value >= 'a' && value <= 'f') return value - 'a' + 10;
    if (value >= 'A' && value <= 'F') return value - 'A' + 10;
    return -1;
}

// Pistache keeps query values raw, so form decoding happens at the route.
std::string url_decode(const std::string& text) {
    std::string result;
    result.reserve(text.size());
    for (std::size_t i = 0; i < text.size(); ++i) {
        const auto high = i + 2 < text.size() && text[i] == '%' ? hex_digit(text[i + 1]) : -1;
        const auto low = high >= 0 ? hex_digit(text[i + 2]) : -1;
        if (high >= 0 && low >= 0) {
            result.push_back(static_cast<char>(high * 16 + low));
            i += 2;
        } else {
            result.push_back(text[i] == '+' ? ' ' : text[i]);
        }
    }
    return result;
}

// Maps a rejected request to its status: invalid input, unknown target, a
// conflict with committed state, or RTL that cannot be analysed (the project
// files are the request's input, so that is 422). Any other failure is a server
// error; SQLite write failures stay 500.
Rest::Route::Result error_response(Http::ResponseWriter& response, const std::exception& error,
                                   const char* fallback) {
    std::cerr << error.what() << '\n';
    if (const auto* request = dynamic_cast<const RequestError*>(&error)) {
        const auto code = request->kind == RequestError::Kind::not_found  ? Http::Code::Not_Found
                          : request->kind == RequestError::Kind::conflict ? Http::Code::Conflict
                                                                          : Http::Code::Bad_Request;
        return respond(response, code, {{"error", request->what()}});
    }
    if (dynamic_cast<const QueryError*>(&error)) {
        return respond(response, Http::Code::Bad_Request, {{"error", error.what()}});
    }
    // A request that needed a parse reports an unreadable or unelaboratable
    // project here. Start-up no longer elaborates, so this only happens per
    // request.
    if (dynamic_cast<const AnalysisError*>(&error)) {
        return respond(response, Http::Code::Unprocessable_Entity, {{"error", error.what()}});
    }
    return respond(response, Http::Code::Internal_Server_Error, {{"error", fallback}});
}

// A route answer is either the body to send or the "not found" signal. The
// signal is not json null: a null body is a legitimate answer, e.g. a module
// variant that has no layout document yet.
struct Answer {
    bool found = true;
    json body = nullptr;
};

// The shared query route turns "not found" into a 404 with a fixed body, like
// every other module query. These are named functions so that a null document
// cannot be confused with the not-found signal.
Answer found(json body) { return {.found = true, .body = std::move(body)}; }
Answer missing() { return {.found = false, .body = nullptr}; }

template <class Query>
auto get_route(Query query) {
    return [query](const Rest::Request& request, Http::ResponseWriter response) {
        try {
            const auto answer = query(request);
            if (!answer.found) return respond(response, Http::Code::Not_Found, {{"error", "not found"}});
            return respond(response, Http::Code::Ok, answer.body);
        } catch (const std::exception& error) {
            return error_response(response, error, "query failed");
        }
    };
}

std::map<std::string, std::string> query_parameters(const Rest::Request& request) {
    std::map<std::string, std::string> parameters;
    for (auto it = request.query().parameters_begin(); it != request.query().parameters_end(); ++it) {
        parameters.emplace(url_decode(it->first), url_decode(it->second));
    }
    return parameters;
}

// A write route parses its JSON object body, applies the change, and maps the
// outcome. Every write is one SQLite transaction, so a rejected request leaves
// the committed state unchanged.
template <class Operation>
Rest::Route::Result write_route(Http::ResponseWriter& response, const Rest::Request& request,
                                Http::Code success, Operation operation) {
    try {
        const auto body = json::parse(request.body(), nullptr, false);
        if (!body.is_object()) {
            return respond(response, Http::Code::Bad_Request, {{"error", "body must be a JSON object"}});
        }
        const auto result = operation(body);
        return respond(response, success, result.is_null() ? json{{"status", "ok"}} : result);
    } catch (const std::exception& error) {
        return error_response(response, error, "request failed");
    }
}

template <class Operation>
Rest::Route::Result no_body_route(Http::ResponseWriter& response, Operation operation) {
    try {
        operation();
        return respond(response, Http::Code::Ok, {{"status", "ok"}});
    } catch (const std::exception& error) {
        return error_response(response, error, "request failed");
    }
}

}  // namespace

void serve(ProjectService& service, std::uint16_t port) {
    Rest::Router router;
    Rest::Routes::Get(router, "/api/modules/:name", get_route([&service](const Rest::Request& request) {
        auto graph = service.module(request.param(":name").as<std::string>(), query_parameters(request));
        return graph.is_null() ? missing() : found(std::move(graph));
    }));
    Rest::Routes::Get(router, "/api/modules/:name/source", get_route([&service](const Rest::Request& request) {
        auto source = service.module_source(request.param(":name").as<std::string>(),
                                            query_parameters(request));
        return source.is_null() ? missing() : found(std::move(source));
    }));
    Rest::Routes::Get(router, "/api/modules/:name/instances/:instance/source", get_route([&service](const Rest::Request& request) {
        // Hierarchical names carry array indexes such as g%5B0%5D.u.
        auto source = service.instance_source(request.param(":name").as<std::string>(),
                                              url_decode(request.param(":instance").as<std::string>()),
                                              query_parameters(request));
        return source.is_null() ? missing() : found(std::move(source));
    }));
    Rest::Routes::Get(router, "/api/modules/:name/ports/:port/source", get_route([&service](const Rest::Request& request) {
        auto source = service.port_source(request.param(":name").as<std::string>(),
                                          url_decode(request.param(":port").as<std::string>()),
                                          query_parameters(request));
        return source.is_null() ? missing() : found(std::move(source));
    }));
    Rest::Routes::Get(router, "/api/modules/:name/nets/:net/source", get_route([&service](const Rest::Request& request) {
        // Hierarchical net names carry array indexes and generate scopes.
        auto source = service.net_source(request.param(":name").as<std::string>(),
                                         url_decode(request.param(":net").as<std::string>()),
                                         query_parameters(request));
        return source.is_null() ? missing() : found(std::move(source));
    }));
    Rest::Routes::Get(router, "/api/modules/:name/blocks/:block/source", get_route([&service](const Rest::Request& request) {
        auto source = service.block_source(request.param(":name").as<std::string>(),
                                           url_decode(request.param(":block").as<std::string>()),
                                           query_parameters(request));
        return source.is_null() ? missing() : found(std::move(source));
    }));
    Rest::Routes::Get(router, "/api/modules/:name/logic-blocks", get_route([&service](const Rest::Request& request) {
        // A null list means the module variant is unknown; the shared route
        // wrapper turns that into 404 like the other module queries.
        auto blocks = service.logic_blocks(request.param(":name").as<std::string>(), query_parameters(request));
        if (blocks.is_null()) return missing();
        return found(json{{"logic_blocks", std::move(blocks)}});
    }));
    Rest::Routes::Post(router, "/api/modules/:name/logic-blocks",
                       [&service](const Rest::Request& request, Http::ResponseWriter response) {
        return write_route(response, request, Http::Code::Created, [&](const json& body) {
            return service.create_logic_block(request.param(":name").as<std::string>(),
                                              query_parameters(request), body);
        });
    });
    Rest::Routes::Patch(router, "/api/modules/:name/logic-blocks/:block",
                        [&service](const Rest::Request& request, Http::ResponseWriter response) {
        return write_route(response, request, Http::Code::Ok, [&](const json& body) -> json {
            service.update_logic_block(request.param(":name").as<std::string>(), query_parameters(request),
                                       url_decode(request.param(":block").as<std::string>()), body);
            return nullptr;
        });
    });
    Rest::Routes::Delete(router, "/api/modules/:name/logic-blocks/:block",
                         [&service](const Rest::Request& request, Http::ResponseWriter response) {
        return no_body_route(response, [&] {
            service.delete_logic_block(request.param(":name").as<std::string>(), query_parameters(request),
                                       url_decode(request.param(":block").as<std::string>()));
        });
    });
    Rest::Routes::Put(router, "/api/modules/:name/logic-blocks/:block/members",
                      [&service](const Rest::Request& request, Http::ResponseWriter response) {
        return write_route(response, request, Http::Code::Ok, [&](const json& body) -> json {
            service.set_logic_block_members(request.param(":name").as<std::string>(), query_parameters(request),
                                            url_decode(request.param(":block").as<std::string>()), body);
            return nullptr;
        });
    });
    Rest::Routes::Get(router, "/api/modules/:name/layout", get_route([&service](const Rest::Request& request) {
        // A variant without a document is a normal state and answers 200 with a
        // null body, which is why the route result distinguishes "not found"
        // from a null body. An unknown module or variant is reported by the
        // service as a RequestError, i.e. a 404.
        return found(service.get_layout(request.param(":name").as<std::string>(), query_parameters(request)));
    }));
    Rest::Routes::Put(router, "/api/modules/:name/layout",
                      [&service](const Rest::Request& request, Http::ResponseWriter response) {
        // The body is the document itself, so any JSON value is parsed and the
        // null-versus-object decision belongs to the service. This route cannot
        // use write_route, which insists on an object body.
        try {
            const auto body = json::parse(request.body(), nullptr, false);
            service.put_layout(request.param(":name").as<std::string>(), query_parameters(request), body);
            return respond(response, Http::Code::Ok, {{"status", "ok"}});
        } catch (const std::exception& error) {
            return error_response(response, error, "request failed");
        }
    });
    // A rescan is a parameterless request: it re-reads what the file list
    // loaded and rebuilds the ordinary index, so the body says nothing and is
    // ignored.
    Rest::Routes::Post(router, "/api/rescan",
                       [&service](const Rest::Request&, Http::ResponseWriter response) {
        return no_body_route(response, [&service] { service.rescan(); });
    });
    // A reload is parameterless too: the body says nothing and is ignored. It
    // answers whether the reloaded file list changed the effective project
    // configuration, which is the only thing that invalidates the library.
    Rest::Routes::Post(router, "/api/reload",
                       [&service](const Rest::Request&, Http::ResponseWriter response) {
        try {
            const auto changed = service.reload();
            return respond(response, Http::Code::Ok, {{"changed", changed}});
        } catch (const std::exception& error) {
            return error_response(response, error, "reload failed");
        }
    });
    Tcp::Listener listener(Address("127.0.0.1", Pistache::Port(port)));
    listener.init(1);
    // The handler creates one request parser per accepted connection, so the
    // limit must be set on the retained handler before the listener runs.
    const auto handler = router.handler();
    handler->setMaxRequestSize(max_request_bytes);
    listener.setHandler(handler);
    listener.bind();
    const auto bound_port = static_cast<std::uint16_t>(listener.getPort());
    if (bound_port == 0) throw std::runtime_error("unable to determine the bound HTTP port");
    std::cout << "Listening on 127.0.0.1:" << bound_port << std::endl;
    listener.run();
}

}  // namespace live_schematic
