#include "http/server.hpp"
#include "app/project_service.hpp"
#include "project/filelist.hpp"

#include <exception>
#include <iostream>
#include <pistache/listener.h>
#include <pistache/router.h>
#include <stdexcept>
#include <string>

namespace live_schematic {
namespace {

using namespace Pistache;
using nlohmann::json;

Rest::Route::Result respond(Http::ResponseWriter& response, Http::Code code, const json& body) {
    response.send(code, body.dump(-1, ' ', false, json::error_handler_t::replace), MIME(Application, Json));
    return Rest::Route::Result::Ok;
}

template <class Query>
auto get_route(Query query) {
    return [query](const Rest::Request& request, Http::ResponseWriter response) {
        try {
            const auto result = query(request);
            if (result.is_null()) return respond(response, Http::Code::Not_Found, {{"error", "not found"}});
            return respond(response, Http::Code::Ok, result);
        } catch (const std::exception& error) {
            std::cerr << error.what() << '\n';
            return respond(response, Http::Code::Internal_Server_Error, {{"error", "query failed"}});
        }
    };
}

Rest::Route::Result reparse_error(Http::ResponseWriter& response, const std::exception& error) {
    std::cerr << error.what() << '\n';
    if (const auto* input = dynamic_cast<const ReparseError*>(&error)) {
        const auto code = input->kind == ReparseError::Kind::not_found ? Http::Code::Not_Found
                                                                     : Http::Code::Unprocessable_Entity;
        return respond(response, code, {{"error", input->what()}});
    }
    return respond(response, Http::Code::Internal_Server_Error, {{"error", "reparse failed"}});
}

}  // namespace

void serve(ProjectService& service, std::uint16_t port) {
    Rest::Router router;
    Rest::Routes::Get(router, "/api/modules/:name", get_route([&service](const Rest::Request& request) {
        return service.module(request.param(":name").as<std::string>());
    }));
    Rest::Routes::Get(router, "/api/modules/:name/source", get_route([&service](const Rest::Request& request) {
        return service.module_source(request.param(":name").as<std::string>());
    }));
    Rest::Routes::Get(router, "/api/modules/:name/instances/:instance/source", get_route([&service](const Rest::Request& request) {
        return service.instance_source(request.param(":name").as<std::string>(),
                                       request.param(":instance").as<std::string>());
    }));
    Rest::Routes::Post(router, "/api/reparse", [&service](const Rest::Request& request, Http::ResponseWriter response) {
        if (!request.body().empty()) {
            return respond(response, Http::Code::Bad_Request, {{"error", "request body must be empty"}});
        }
        try {
            service.reparse();
            return respond(response, Http::Code::Ok, {{"status", "ok"}});
        } catch (const std::exception& error) {
            return reparse_error(response, error);
        }
    });
    Rest::Routes::Post(router, "/api/reparse/file", [&service](const Rest::Request& request, Http::ResponseWriter response) {
        try {
            std::size_t keys = 0;
            const auto parsed = json::parse(request.body(), [&keys](int, json::parse_event_t event, json&) {
                if (event == json::parse_event_t::key) ++keys;
                return true;
            }, false);
            const auto bad_path = [&] {
                return respond(response, Http::Code::Bad_Request, {{"error", "body must contain one nonempty path string"}});
            };
            if (!parsed.is_object() || keys != 1 || !parsed.contains("path") || !parsed["path"].is_string()) {
                return bad_path();
            }
            const auto& path = parsed["path"].get_ref<const std::string&>();
            if (path.empty() || path.find('\0') != std::string::npos) return bad_path();
            service.reparse_file(path_from_utf8(path));
            return respond(response, Http::Code::Ok, {{"status", "ok"}});
        } catch (const std::exception& error) {
            return reparse_error(response, error);
        }
    });

    Tcp::Listener listener(Address("127.0.0.1", Pistache::Port(port)));
    listener.init(1);
    listener.setHandler(router.handler());
    listener.bind();
    const auto bound_port = static_cast<std::uint16_t>(listener.getPort());
    if (bound_port == 0) throw std::runtime_error("unable to determine the bound HTTP port");
    std::cout << "Listening on 127.0.0.1:" << bound_port << std::endl;
    listener.run();
}

}  // namespace live_schematic
