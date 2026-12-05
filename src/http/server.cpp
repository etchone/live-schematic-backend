#include "http/server.hpp"
#include "storage/storage.hpp"

#include <exception>
#include <iostream>
#include <pistache/listener.h>
#include <pistache/router.h>
#include <stdexcept>

namespace live_schematic {
namespace {

using namespace Pistache;
using nlohmann::json;

Rest::Route::Result respond(Http::ResponseWriter& response, Http::Code code, const json& body) {
    response.send(code, body.dump(), MIME(Application, Json));
    return Rest::Route::Result::Ok;
}

template<class Query>
auto route(Query query) {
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

}  // namespace

void serve(const Storage& storage, std::uint16_t port) {
    Rest::Router router;
    Rest::Routes::Get(router, "/api/modules/:name", route([&storage](const Rest::Request& request) {
        return storage.module(request.param(":name").as<std::string>());
    }));
    Rest::Routes::Get(router, "/api/modules/:name/source", route([&storage](const Rest::Request& request) {
        return storage.module_source(request.param(":name").as<std::string>());
    }));
    Rest::Routes::Get(router, "/api/modules/:name/instances/:instance/source", route([&storage](const Rest::Request& request) {
        return storage.instance_source(request.param(":name").as<std::string>(),
                                       request.param(":instance").as<std::string>());
    }));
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
