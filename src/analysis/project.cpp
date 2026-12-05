#include "project.hpp"

#include <algorithm>
#include <cstdint>
#include <fstream>
#include <iterator>
#include <stdexcept>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <utility>

namespace live_schematic {
namespace {

using Path = std::filesystem::path;
using Text = std::string_view;

[[noreturn]] void fail(const Path& file, int line, const std::string& message) {
    throw std::runtime_error(file.string() + ':' + std::to_string(line) + ": " + message);
}

bool digit(char ch) { return ch >= '0' && ch <= '9'; }
bool letter(char ch) { return (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') || ch == '_'; }
bool word_char(char ch) { return letter(ch) || digit(ch) || ch == '$'; }

bool keyword(Text text) {
    static const std::unordered_set<Text> words = {
        "accept_on", "alias", "always", "always_comb", "always_ff", "always_latch", "and",
        "assert", "assign", "assume", "automatic", "before", "begin", "bind", "bins",
        "binsof", "bit", "break", "buf", "bufif0", "bufif1", "byte", "case", "casex", "casez",
        "cell", "chandle", "checker", "class", "clocking", "cmos", "config", "const",
        "constraint", "context", "continue", "cover", "covergroup", "coverpoint", "cross",
        "deassign", "default", "defparam", "design", "disable", "dist", "do", "edge", "else",
        "end", "endcase", "endchecker", "endclass", "endclocking", "endconfig", "endfunction",
        "endgenerate", "endgroup", "endinterface", "endmodule", "endpackage", "endprimitive",
        "endprogram", "endproperty", "endspecify", "endsequence", "endtable", "endtask", "enum",
        "event", "eventually", "expect", "export", "extends", "extern", "final", "first_match",
        "for", "force", "foreach", "forever", "fork", "forkjoin", "function", "generate",
        "genvar", "global", "highz0", "highz1", "if", "iff", "ifnone", "ignore_bins", "illegal_bins",
        "implements", "implies", "import", "incdir", "include", "initial", "inout", "input",
        "inside", "instance", "int", "integer", "interconnect", "interface", "intersect", "join",
        "join_any", "join_none", "large", "let", "liblist", "library", "local", "localparam",
        "logic", "longint", "macromodule", "matches", "medium", "modport", "module", "nand",
        "negedge", "nettype", "new", "nexttime", "nmos", "nor", "noshowcancelled", "not", "notif0",
        "notif1", "null", "or", "output", "package", "packed", "parameter", "pmos", "posedge",
        "primitive", "priority", "program", "property", "protected", "pull0", "pull1", "pulldown",
        "pullup", "pulsestyle_ondetect", "pulsestyle_onevent", "pure", "rand", "randc", "randcase",
        "randsequence", "rcmos", "real", "realtime", "ref", "reg", "reject_on", "release", "repeat",
        "restrict", "return", "rnmos", "rpmos", "rtran", "rtranif0", "rtranif1", "s_always",
        "s_eventually", "s_nexttime", "s_until", "s_until_with", "scalared", "sequence", "shortint",
        "shortreal", "showcancelled", "signed", "small", "soft", "solve", "specify", "specparam",
        "static", "string", "strong", "strong0", "strong1", "struct", "super", "supply0", "supply1",
        "sync_accept_on", "sync_reject_on", "table", "tagged", "task", "this", "throughout", "time",
        "timeprecision", "timeunit", "tran", "tranif0", "tranif1", "tri", "tri0", "tri1", "triand",
        "trior", "trireg", "type", "typedef", "union", "unique", "unique0", "unsigned", "until",
        "until_with", "untyped", "use", "uwire", "var", "vectored", "virtual", "void", "wait",
        "wait_order", "wand", "weak", "weak0", "weak1", "while", "wildcard", "wire", "with",
        "within", "wor", "xnor", "xor"
    };
    return words.count(text) != 0;
}

struct Token { Text text; int line; };

std::vector<Token> lex(const Path& file, Text source) {
    std::vector<Token> tokens;
    if (source.substr(0, 3) == "\xef\xbb\xbf") source.remove_prefix(3);
    int line = 1;
    while (!source.empty()) {
        const char first = source.front();
        if (first == '\r' || first == '\n') {
            source.remove_prefix(source.substr(0, 2) == "\r\n" ? 2 : 1);
            ++line;
        } else if (first == ' ' || first == '\t' || first == '\f' || first == '\v') {
            source.remove_prefix(1);
        } else if (source.substr(0, 2) == "//") {
            source.remove_prefix(std::min(source.find_first_of("\r\n"), source.size()));
        } else if (source.substr(0, 2) == "/*") {
            const auto end = source.find("*/", 2);
            if (end == Text::npos) fail(file, line, "unterminated block comment");
            for (std::size_t i = 2; i < end; ++i) {
                if (source[i] == '\n' || (source[i] == '\r' && source[i + 1] != '\n')) ++line;
            }
            source.remove_prefix(end + 2);
        } else {
            std::size_t size = 1;
            if (word_char(first)) {
                while (size < source.size() && word_char(source[size])) ++size;
            } else {
                for (const Text op : {"<<<", ">>>", "===", "!==", "==?", "!=?", "<=", ">=",
                                      "==", "!=", "&&", "||", "<<", ">>", "~^", "^~", "~&",
                                      "~|", "++", "--", "**", "+:", "-:", "->", "=>"}) {
                    if (source.substr(0, op.size()) != op) continue;
                    size = op.size();
                    break;
                }
            }
            tokens.push_back({source.substr(0, size), line});
            source.remove_prefix(size);
        }
    }
    tokens.push_back({{}, line});
    return tokens;
}

struct Connection { std::string port, net; int line; };
struct Signal { std::string name; int line; };
struct Event { Signal signal; std::string edge; };

struct Accesses {
    struct Entry { Signal signal; bool write; };
    std::unordered_set<std::string> reads, writes;
    std::vector<Entry> entries;
    std::size_t reset_guard = 0;

    void add(Signal signal, bool write) {
        if ((write ? writes : reads).insert(signal.name).second) {
            entries.push_back({std::move(signal), write});
        }
    }
};

struct Draft {
    Module module;
    std::vector<std::vector<Connection>> connections;
    std::unordered_set<std::string> nets, domain_ids;
    std::unordered_map<std::string, std::size_t> ports, block_names;
    std::vector<Signal> functional_signals;
};

std::string read_source(const Path& file) {
    if (!std::filesystem::is_regular_file(file)) fail(file, 1, "cannot read RTL source");
    std::ifstream input(file, std::ios::binary);
    if (!input) fail(file, 1, "cannot read RTL source");
    return {std::istreambuf_iterator<char>(input), {}};
}

class Parser {
public:
    explicit Parser(const SourceSnapshot& source)
        : file_(source.file), tokens_(lex(file_, source.text)) {}

    std::vector<Draft> parse() {
        std::vector<Draft> modules;
        while (!peek().empty()) modules.push_back(module());
        return modules;
    }

private:
    const Path& file_;
    std::vector<Token> tokens_;
    std::size_t cursor_ = 0;

    Text peek() const { return tokens_[cursor_].text; }
    int line() const { return tokens_[cursor_].line; }
    int last_line() const { return tokens_[cursor_ - 1].line; }

    bool take(Text token) {
        if (peek() != token) return false;
        ++cursor_;
        return true;
    }

    void expect(Text token) {
        if (!take(token)) fail(file_, line(), "expected '" + std::string(token) + "'");
    }

    std::string name() {
        const auto text = peek();
        if (text.empty() || !letter(text.front()) || keyword(text)) {
            fail(file_, line(), "expected identifier in supported RTL subset");
        }
        ++cursor_;
        return std::string(text);
    }

    std::string bound() {
        std::string result;
        if (take("-")) result = "-";
        else if (take("+")) result = "+";
        const auto text = peek();
        if (text.empty() || !digit(text.front()) || text.find_first_not_of("0123456789_") != Text::npos) {
            fail(file_, line(), "expected decimal packed range bound");
        }
        ++cursor_;
        return result.append(text);
    }

    bool direction() const { return peek() == "input" || peek() == "output" || peek() == "inout"; }
    bool net_type() const { return peek() == "wire" || peek() == "reg" || peek() == "logic"; }

    std::string data_type() {
        std::string type = "wire";
        if (net_type()) {
            type = tokens_[cursor_++].text;
            if (type == "wire" && take("logic")) type += " logic";
        }
        if (take("signed")) type += " signed";
        else if (take("unsigned")) type += " unsigned";
        while (take("[")) {
            const auto left = bound();
            expect(":");
            const auto right = bound();
            expect("]");
            type += " [" + left + ':' + right + ']';
        }
        return type;
    }

    std::string declare(std::unordered_set<std::string>& names) {
        const auto declared_at = line();
        auto identifier = name();
        if (!names.insert(identifier).second) fail(file_, declared_at, "duplicate declaration: " + identifier);
        return identifier;
    }

    void ports(Draft& draft, std::unordered_set<std::string>& names) {
        std::string direction_name, type;
        do {
            if (direction()) {
                direction_name = tokens_[cursor_++].text;
                type = data_type();
            } else if (direction_name.empty()) {
                fail(file_, line(), "expected ANSI port direction");
            }
            auto port = declare(names);
            draft.ports.emplace(port, draft.module.ports.size());
            draft.nets.insert(port);
            draft.module.ports.push_back({port, direction_name});
            draft.module.nets.push_back({std::move(port), type});
        } while (take(","));
        expect(")");
    }

    void nets(Draft& draft, std::unordered_set<std::string>& names) {
        const auto type = data_type();
        do {
            auto net = declare(names);
            draft.nets.insert(net);
            draft.module.nets.push_back({std::move(net), type});
        } while (take(","));
        expect(";");
    }

    void instance(Draft& draft, std::unordered_set<std::string>& names) {
        const auto start = line();
        const auto target = name();
        auto instance_name = declare(names);
        expect("(");
        std::vector<Connection> connections;
        if (!take(")")) {
            const bool named = peek() == ".";
            do {
                Connection connection{{}, {}, line()};
                if (named) {
                    expect(".");
                    connection.port = name();
                    expect("(");
                    if (!take(")")) {
                        connection.net = name();
                        expect(")");
                    }
                } else if (peek() != "," && peek() != ")") {
                    connection.net = name();
                }
                connections.push_back(std::move(connection));
            } while (take(","));
            expect(")");
        }
        expect(";");
        draft.module.instances.push_back({std::move(instance_name), target, {file_, start, last_line()}});
        draft.connections.push_back(std::move(connections));
    }

    Signal signal() {
        const auto at = line();
        return {name(), at};
    }

    void literal() {
        if (peek() != "'") {
            if (peek().find_first_not_of("0123456789_") != Text::npos) {
                fail(file_, line(), "expected decimal literal");
            }
            ++cursor_;
            if (!take("'")) return;
        } else {
            ++cursor_;
            if (peek().size() == 1 && Text("01xXzZ").find(peek().front()) != Text::npos) {
                ++cursor_;
                return;
            }
        }
        auto value = peek();
        if (!value.empty() && (value.front() == 's' || value.front() == 'S')) value.remove_prefix(1);
        const auto base = value.empty() ? '\0' : value.front();
        Text digits;
        switch (base) {
            case 'b': case 'B': digits = "01xXzZ_"; break;
            case 'o': case 'O': digits = "01234567xXzZ_"; break;
            case 'd': case 'D': digits = "0123456789xXzZ_"; break;
            case 'h': case 'H': digits = "0123456789abcdefABCDEFxXzZ_"; break;
            default: fail(file_, line(), "expected based literal");
        }
        value.remove_prefix(1);
        if (value.empty()) value = tokens_[++cursor_].text;
        if (value.empty() || value.front() == '_' || value.find_first_not_of(digits) != Text::npos) {
            fail(file_, line(), "invalid based literal");
        }
        ++cursor_;
    }

    void selects(Accesses& accesses) {
        while (take("[")) {
            expression(accesses);
            if (take(":")) expression(accesses);
            expect("]");
        }
    }

    void operand(Accesses& accesses) {
        static const std::unordered_set<Text> unary = {"!", "~", "+", "-", "&", "|", "^", "~&", "~|", "~^", "^~"};
        while (unary.count(peek())) ++cursor_;
        if (take("(")) {
            expression(accesses);
            expect(")");
        } else if (peek() == "'" || (!peek().empty() && digit(peek().front()))) {
            literal();
        } else {
            const auto position = cursor_;
            auto net = signal();
            if (position != accesses.reset_guard) accesses.add(std::move(net), false);
            selects(accesses);
        }
    }

    void expression(Accesses& accesses) {
        // Operator order has no effect on the set of dependencies.
        static const std::unordered_set<Text> binary = {
            "+", "-", "*", "/", "%", "&", "|", "^", "^~", "~^", "&&", "||", "<", "<=", ">", ">=",
            "==", "!=", "===", "!==", "<<", ">>", "<<<", ">>>"
        };
        operand(accesses);
        while (binary.count(peek())) {
            ++cursor_;
            operand(accesses);
        }
        if (take("?")) {
            expression(accesses);
            expect(":");
            expression(accesses);
        }
    }

    void assignment(Accesses& accesses, bool procedural) {
        accesses.add(signal(), true);
        selects(accesses);
        if (!procedural || !take("<=")) expect("=");
        expression(accesses);
        expect(";");
    }

    void statement(Accesses& accesses) {
        if (take("begin")) {
            while (!take("end")) statement(accesses);
        } else if (take("if")) {
            expect("(");
            expression(accesses);
            expect(")");
            statement(accesses);
            if (take("else")) statement(accesses);
        } else {
            assignment(accesses, true);
        }
    }

    Event event() {
        const auto edge = peek();
        if (!take("posedge") && !take("negedge")) fail(file_, line(), "expected clock or reset edge");
        return {signal(), std::string(edge)};
    }

    std::size_t reset_guard(const Event& candidate) const {
        auto position = cursor_;
        while (tokens_[position].text == "begin") ++position;
        if (tokens_[position].text != "if" || tokens_[++position].text != "(") return 0;
        ++position;
        const bool negated = tokens_[position].text == "!";
        if (negated) ++position;
        if (tokens_[position].text != candidate.signal.name || tokens_[position + 1].text != ")") return 0;
        return negated == (candidate.edge == "negedge") ? position : 0;
    }

    std::string domain(Draft& draft, Accesses& accesses, bool always_ff) {
        expect("@");
        const auto at = line();
        const bool parenthesized = take("(");
        if (take("*")) {
            if (always_ff) fail(file_, at, "always_ff requires an edge event");
            if (parenthesized) expect(")");
            return {};
        }
        if (!parenthesized) fail(file_, at, "expected parenthesized edge event");
        auto clock = event();
        Event reset{};
        if (take("or") || take(",")) {
            reset = event();
            expect(")");
            if (clock.signal.name == reset.signal.name) fail(file_, at, "clock and reset must be distinct");
            if (const auto guard = reset_guard(clock)) {
                accesses.reset_guard = guard;
                std::swap(clock, reset);
            } else if (const auto guard = reset_guard(reset)) {
                accesses.reset_guard = guard;
            } else {
                fail(file_, at, "expected a leading if matching the asynchronous reset edge");
            }
            draft.functional_signals.push_back(reset.signal);
        } else {
            expect(")");
        }
        draft.functional_signals.push_back(clock.signal);
        auto id = clock.signal.name + ':' + clock.edge;
        if (!reset.signal.name.empty()) id += ':' + reset.signal.name + ':' + reset.edge;
        if (draft.domain_ids.insert(id).second) {
            draft.module.domains.push_back({id, std::move(clock.signal.name), std::move(clock.edge),
                                            std::move(reset.signal.name), std::move(reset.edge)});
        }
        return id;
    }

    std::string block_name(std::size_t first, const std::string& kind) const {
        // Hash tokens rather than lines so comments and formatting do not change the name.
        std::uint64_t hash = 14695981039346656037ULL;
        constexpr auto prime = 1099511628211ULL;
        for (auto index = first; index < cursor_; ++index) {
            for (const unsigned char byte : tokens_[index].text) hash = (hash ^ byte) * prime;
            hash *= prime;
        }
        return kind + '@' + std::to_string(hash);
    }

    void functional_block(Draft& draft) {
        const auto first = cursor_;
        const auto start = line();
        const auto kind = std::string(tokens_[cursor_++].text);
        Accesses accesses;
        std::string domain_id;
        if (kind == "assign") {
            assignment(accesses, false);
        } else {
            domain_id = domain(draft, accesses, kind == "always_ff");
            statement(accesses);
        }
        const auto end = last_line();
        auto block = block_name(first, kind);
        const auto count = ++draft.block_names[block];
        if (count > 1) block += ':' + std::to_string(count);
        draft.module.blocks.push_back({block, kind, {file_, start, end}, std::move(domain_id)});
        for (auto& entry : accesses.entries) {
            draft.module.accesses.push_back({block, entry.signal.name, entry.write ? "write" : "read"});
            draft.functional_signals.push_back(std::move(entry.signal));
        }
    }

    Draft module() {
        const auto start = line();
        expect("module");
        Draft draft;
        draft.module.name = name();
        std::unordered_set<std::string> names;
        if (take("(") && !take(")")) ports(draft, names);
        expect(";");
        while (!take("endmodule")) {
            if (peek().empty()) fail(file_, line(), "expected 'endmodule'");
            if (net_type()) nets(draft, names);
            else if (peek() == "assign" || peek() == "always" || peek() == "always_ff") functional_block(draft);
            else instance(draft, names);
        }
        if (take(":")) {
            if (name() != draft.module.name) fail(file_, last_line(), "endmodule label does not match module name");
        }
        for (const auto& ref : draft.functional_signals) {
            if (!draft.nets.count(ref.name)) fail(file_, ref.line, "undeclared net: " + ref.name);
        }
        draft.module.source = {file_, start, last_line()};
        return draft;
    }
};

void bind(Draft& owner, const std::vector<Draft>& modules,
          const std::unordered_map<std::string, std::size_t>& index, bool allow_missing_modules) {
    for (std::size_t i = 0; i < owner.module.instances.size(); ++i) {
        const auto& instance = owner.module.instances[i];
        const auto& file = instance.source.file;
        const auto target = index.find(instance.target);
        const auto& connections = owner.connections[i];
        for (const auto& connection : connections) {
            if (!connection.net.empty() && owner.nets.count(connection.net) == 0) {
                fail(file, connection.line, "undeclared net: " + connection.net);
            }
        }
        if (target == index.end()) {
            if (allow_missing_modules) continue;
            fail(file, instance.source.start_line, "unknown module: " + instance.target);
        }
        const auto& definition = modules[target->second];
        std::unordered_set<std::size_t> seen;
        for (std::size_t j = 0; j < connections.size(); ++j) {
            const auto& connection = connections[j];
            std::size_t port_index = j;
            if (!connection.port.empty()) {
                const auto match = definition.ports.find(connection.port);
                if (match == definition.ports.end()) fail(file, connection.line, "unknown port: " + connection.port);
                port_index = match->second;
                if (!seen.insert(port_index).second) fail(file, connection.line, "duplicate port connection: " + connection.port);
            } else if (port_index >= definition.module.ports.size()) {
                fail(file, connection.line, "too many positional port connections");
            }
            if (connection.net.empty()) continue;
            const auto& port = definition.module.ports[port_index];
            auto& endpoints = owner.module.endpoints;
            if (port.direction != "input") endpoints.push_back({connection.net, instance.name, port.name, "driver"});
            if (port.direction != "output") endpoints.push_back({connection.net, instance.name, port.name, "consumer"});
        }
    }
}

}  // namespace

SourceSnapshot read_source_snapshot(const Path& file) {
    const auto mtime = std::filesystem::last_write_time(file);
    auto text = read_source(file);
    if (std::filesystem::last_write_time(file) != mtime) {
        fail(file, 1, "RTL source changed while reading");
    }
    return {file, std::move(text), mtime};
}

std::vector<Module> analyze(const std::vector<SourceSnapshot>& sources, bool allow_missing_modules) {
    std::vector<Draft> drafts;
    std::unordered_map<std::string, std::size_t> index;
    for (const auto& source : sources) {
        for (auto& draft : Parser(source).parse()) {
            if (!index.emplace(draft.module.name, drafts.size()).second) {
                fail(source.file, draft.module.source.start_line, "duplicate module: " + draft.module.name);
            }
            drafts.push_back(std::move(draft));
        }
    }
    for (auto& draft : drafts) bind(draft, drafts, index, allow_missing_modules);
    std::vector<Module> result;
    result.reserve(drafts.size());
    for (auto& draft : drafts) result.push_back(std::move(draft.module));
    return result;
}

std::vector<Module> analyze(const std::vector<Path>& sources) {
    std::vector<SourceSnapshot> snapshots;
    snapshots.reserve(sources.size());
    for (const auto& source : sources) snapshots.push_back(read_source_snapshot(source));
    return analyze(snapshots);
}

}  // namespace live_schematic
