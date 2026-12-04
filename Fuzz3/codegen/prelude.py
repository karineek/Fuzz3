"""C++ shared by every generated program.

The program reads its value recipes from stdin (the seed's FUZZ3-DATA block),
expands them on the host with a fixed PRNG (identical on CPU and GPU builds),
enforces the declared value domain (no NaN, clamping, sorting, index range,
permutation) and prints one JSON object compatible with the plain statistical
oracles:  {"type":"vector","dtype":"mixed","shape":[N],"data":[...]} (the leaves'
values, concatenated; FUZZ3_CODEGEN_PARTS=1 adds per-leaf dtype/shape).

Exit codes: 0 ok, 2 rejected precondition (invalid input, not a bug),
3 exception raised by the library under test.
"""

COMMON_PRELUDE = r"""
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <iostream>
#include <limits>
#include <map>
#include <numeric>
#include <stdexcept>
#include <string>
#include <type_traits>
#include <utility>
#include <vector>

namespace fz {

struct Reject : std::runtime_error {
    using std::runtime_error::runtime_error;
};

template <class T>
struct Fmt {
    static constexpr int mant = std::numeric_limits<T>::digits - 1;
    static constexpr int emin = std::numeric_limits<T>::min_exponent - 1;
    static constexpr int emax = std::numeric_limits<T>::max_exponent - 1;
};

// Conversions between the element type and double; specialised for half types.
template <class T>
struct Conv {
    static T from(double d) {
        if constexpr (std::is_floating_point<T>::value && sizeof(T) < sizeof(double)) {
            // Out-of-range double -> float casts are undefined; round them to inf.
            const double limit = (2.0 - std::ldexp(1.0, -Fmt<T>::mant - 1)) *
                                 std::ldexp(1.0, Fmt<T>::emax);
            if (d >= limit) return std::numeric_limits<T>::infinity();
            if (d <= -limit) return -std::numeric_limits<T>::infinity();
        }
        return static_cast<T>(d);
    }
    static double to(T x) { return static_cast<double>(x); }
};

inline bool special(int mant, int emin, int emax, const std::string& t, double& out) {
    const double inf = std::numeric_limits<double>::infinity();
    const double denorm = std::ldexp(1.0, emin - mant);
    const double normal = std::ldexp(1.0, emin);
    const double largest = (2.0 - std::ldexp(1.0, -mant)) * std::ldexp(1.0, emax);
    if (t == "nan") out = std::numeric_limits<double>::quiet_NaN();
    else if (t == "inf") out = inf;
    else if (t == "-inf") out = -inf;
    else if (t == "-0") out = -0.0;
    else if (t == "denorm_min") out = denorm;
    else if (t == "-denorm_min") out = -denorm;
    else if (t == "max_sub") out = normal - denorm;
    else if (t == "-max_sub") out = denorm - normal;
    else if (t == "min_normal") out = normal;
    else if (t == "-min_normal") out = -normal;
    else if (t == "max") out = largest;
    else if (t == "lowest") out = -largest;
    else if (t == "eps") out = std::ldexp(1.0, -mant);
    else if (t == "1+eps") out = 1.0 + std::ldexp(1.0, -mant);
    else if (t == "1-eps") out = 1.0 - std::ldexp(1.0, -mant - 1);
    else return false;
    return true;
}

template <class T>
double fvalue(const std::string& t) {
    double d = 0.0;
    if (special(Fmt<T>::mant, Fmt<T>::emin, Fmt<T>::emax, t, d)) return d;
    return std::strtod(t.c_str(), nullptr);
}

template <class T>
long long ivalue(const std::string& t) {
    using L = std::numeric_limits<T>;
    if (t == "min") return static_cast<long long>(L::min());
    if (t == "max") return static_cast<long long>(L::max());
    if (t == "min+1") return static_cast<long long>(L::min()) + 1;
    if (t == "max-1") return static_cast<long long>(L::max()) - 1;
    return std::strtoll(t.c_str(), nullptr, 10);
}

template <class T>
T lit(const char* t) {
    if constexpr (std::is_integral<T>::value) return static_cast<T>(ivalue<T>(t));
    else return Conv<T>::from(fvalue<T>(t));
}

struct Rng {
    uint64_t s;
    explicit Rng(uint64_t seed) : s(seed) {}
    uint64_t next() {
        uint64_t z = (s += 0x9E3779B97F4A7C15ULL);
        z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
        z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
        return z ^ (z >> 31);
    }
    double unit() { return static_cast<double>(next() >> 11) * 0x1.0p-53; }
    uint64_t below(uint64_t n) { return n ? next() % n : 0; }
};

struct Recipe {
    std::string pat;
    uint64_t seed = 0;
    double a = 0, b = 0;
    long long k = 0;
    std::string post;
    double pk = 0;
    std::vector<std::pair<long long, std::string>> ov;
    std::vector<std::string> vals;
    bool has(const char* step) const {
        const std::string s = "," + post + ",";
        return s.find("," + std::string(step) + ",") != std::string::npos;
    }
};

inline std::map<std::string, Recipe>& recipes() {
    static std::map<std::string, Recipe> table;
    return table;
}

inline std::map<std::string, long long>& dims() {
    static std::map<std::string, long long> table;
    return table;
}

// Extent of a dimension symbol, read from the data block.
inline long long dim(const char* name) {
    const auto found = dims().find(name);
    if (found == dims().end()) throw Reject(std::string("missing dimension ") + name);
    return found->second;
}

inline void load_recipes(std::istream& in) {
    std::string tag;
    while (in >> tag) {
        if (tag == "DIM") {
            std::string name;
            long long value = -1;
            if (!(in >> name >> value) || value < 0) throw Reject("malformed DIM line");
            dims()[name] = value;
            continue;
        }
        if (tag != "BUF") throw Reject("malformed data block");
        Recipe r;
        std::string id, a, b, pk;
        std::size_t nov = 0, nvals = 0;
        if (!(in >> id >> r.pat >> r.seed >> a >> b >> r.k >> r.post >> pk >> nov))
            throw Reject("truncated data block");
        r.a = std::strtod(a.c_str(), nullptr);
        r.b = std::strtod(b.c_str(), nullptr);
        r.pk = std::strtod(pk.c_str(), nullptr);
        for (std::size_t i = 0; i < nov; ++i) {
            long long idx = 0;
            std::string tok;
            if (!(in >> idx >> tok)) throw Reject("truncated override");
            r.ov.emplace_back(idx, tok);
        }
        if (!(in >> nvals)) throw Reject("truncated data block");
        for (std::size_t i = 0; i < nvals; ++i) {
            std::string tok;
            if (!(in >> tok)) throw Reject("truncated values");
            r.vals.push_back(tok);
        }
        recipes()[id] = r;
    }
}

inline std::size_t wrap_index(long long idx, std::size_t n) {
    const long long m = static_cast<long long>(n);
    return static_cast<std::size_t>(((idx % m) + m) % m);
}

template <class T>
void gen_float(const Recipe& r, Rng& g, std::vector<T>& out) {
    static const char* specials[] = {"0", "-0", "denorm_min", "-denorm_min", "max_sub",
                                     "min_normal", "-min_normal", "max", "lowest", "eps",
                                     "1+eps", "1-eps", "inf", "-inf", "nan"};
    const std::size_t n = out.size();
    const double largest = fvalue<T>("max");
    const double denorm = fvalue<T>("denorm_min");
    const uint64_t mantissas = (1ULL << Fmt<T>::mant) - 1;
    for (std::size_t i = 0; i < n; ++i) {
        const std::string& p = r.pat;
        const double sign = (g.next() & 1) ? -1.0 : 1.0;
        const double u = g.unit();
        double x = 0.0;
        if (p == "bits") {
            const uint64_t bits = g.next();
            std::memcpy(&out[i], &bits, sizeof(T) < 8 ? sizeof(T) : 8);
            continue;
        }
        if (p == "uniform") x = r.a + (r.b - r.a) * u;
        else if (p == "normal") {
            double s = u;
            for (int j = 0; j < 11; ++j) s += g.unit();
            x = r.a + r.b * (s - 6.0);
        } else if (p == "constant") x = r.a;
        else if (p == "iota") x = r.a + r.b * static_cast<double>(i);
        else if (p == "alternating") x = (i % 2) ? -r.a : r.a;
        else if (p == "few_unique") x = r.a + r.b * static_cast<double>(g.below(r.k > 0 ? r.k : 1));
        else if (p == "huge") x = sign * largest * (0.5 + 0.5 * u);
        else if (p == "subnormal") x = sign * denorm * static_cast<double>(1 + g.below(mantissas));
        else if (p == "pow2") {
            long long lo = static_cast<long long>(r.a), hi = static_cast<long long>(r.b);
            if (hi < lo) std::swap(lo, hi);
            x = sign * std::ldexp(1.0, static_cast<int>(lo + static_cast<long long>(g.below(hi - lo + 1))));
        } else if (p == "cancel") {
            const int m = static_cast<int>(i % 3);
            x = m == 0 ? r.a : (m == 1 ? r.b : -r.a);
        } else if (p == "mixed") {
            x = r.a + (r.b - r.a) * u;
            if (g.below(1000) < static_cast<uint64_t>(r.k)) x = fvalue<T>(specials[g.below(15)]);
        } else if (p == "explicit") x = i < r.vals.size() ? fvalue<T>(r.vals[i]) : 0.0;
        else if (p == "extreme" || p == "index") x = fvalue<T>(specials[g.below(12)]);
        else throw Reject("unknown pattern " + p);
        out[i] = Conv<T>::from(x);
    }
    for (const auto& item : r.ov) {
        if (n) out[wrap_index(item.first, n)] = Conv<T>::from(fvalue<T>(item.second));
    }
    const bool nonan = r.has("nonan"), clamp = r.has("clamp");
    for (T& value : out) {
        double d = Conv<T>::to(value);
        bool changed = false;
        if (nonan && d != d) { d = 0.0; changed = true; }
        if (clamp && d > r.pk) { d = r.pk; changed = true; }
        if (clamp && d < -r.pk) { d = -r.pk; changed = true; }
        if (changed) value = Conv<T>::from(d);
    }
    if (r.has("sort") || r.has("rsort")) {
        // Sort in double space: exact for every element type, and avoids ADL
        // swap ambiguities of library half types.
        std::vector<double> keys(n);
        for (std::size_t i = 0; i < n; ++i) keys[i] = Conv<T>::to(out[i]);
        if (r.has("sort")) std::sort(keys.begin(), keys.end());
        else std::sort(keys.begin(), keys.end(), [](double a, double b) { return a > b; });
        for (std::size_t i = 0; i < n; ++i) out[i] = Conv<T>::from(keys[i]);
    }
}

template <class T>
void gen_int(const Recipe& r, Rng& g, std::vector<T>& out) {
    using L = std::numeric_limits<T>;
    const std::size_t n = out.size();
    const long long lo = static_cast<long long>(L::min());
    const long long hi = static_cast<long long>(L::max());
    const long long extremes[] = {lo, hi, lo + 1, hi - 1, 0, -1, 1};
    for (std::size_t i = 0; i < n; ++i) {
        const std::string& p = r.pat;
        long long x = 0;
        long long a = static_cast<long long>(r.a), b = static_cast<long long>(r.b);
        if (p == "uniform" || p == "mixed" || p == "normal") {
            if (b < a) std::swap(a, b);
            const unsigned long long span = static_cast<unsigned long long>(b - a) + 1ULL;
            x = span ? a + static_cast<long long>(g.below(span)) : static_cast<long long>(g.next());
            if (p == "mixed" && g.below(1000) < static_cast<uint64_t>(r.k)) x = extremes[g.below(7)];
        } else if (p == "constant") x = a;
        else if (p == "iota") x = a + b * static_cast<long long>(i);
        else if (p == "alternating") x = (i % 2) ? -a : a;
        else if (p == "few_unique") x = a + b * static_cast<long long>(g.below(r.k > 0 ? r.k : 1));
        else if (p == "extreme" || p == "huge") x = extremes[g.below(7)];
        else if (p == "index") x = static_cast<long long>(g.below(r.k > 0 ? r.k : 1));
        else if (p == "bits") x = static_cast<long long>(g.next());
        else if (p == "subnormal") x = static_cast<long long>(g.below(3)) - 1;
        else if (p == "pow2") x = ((g.next() & 1) ? -1LL : 1LL) << g.below(sizeof(T) * 8 - 1);
        else if (p == "cancel") x = (i % 3 == 0) ? a : ((i % 3 == 1) ? b : -a);
        else if (p == "explicit") x = i < r.vals.size() ? ivalue<T>(r.vals[i]) : 0;
        else throw Reject("unknown pattern " + p);
        out[i] = static_cast<T>(x);
    }
    for (const auto& item : r.ov) {
        if (n) out[wrap_index(item.first, n)] = static_cast<T>(ivalue<T>(item.second));
    }
    if (r.has("clamp")) {
        const long long bound = static_cast<long long>(r.pk);
        for (T& value : out) {
            long long v = static_cast<long long>(value);
            v = std::max(-bound, std::min(bound, v));
            value = static_cast<T>(v);
        }
    }
    if (r.has("mod")) {
        const long long m = static_cast<long long>(r.pk) > 0 ? static_cast<long long>(r.pk) : 1;
        for (T& value : out) value = static_cast<T>(((static_cast<long long>(value) % m) + m) % m);
    }
    if (r.has("perm")) {
        for (std::size_t i = 0; i < n; ++i) out[i] = static_cast<T>(i);
        if (r.pat == "reverse" || r.pat == "constant") std::reverse(out.begin(), out.end());
        else if (r.pat != "iota")
            for (std::size_t i = n; i > 1; --i) std::swap(out[i - 1], out[g.below(i)]);
    }
    if (r.has("sort")) std::sort(out.begin(), out.end());
    if (r.has("rsort")) std::sort(out.begin(), out.end(), [](T a, T b) { return a > b; });
}

template <class T>
std::vector<T> gen(const char* id, std::size_t n) {
    const auto found = recipes().find(id);
    if (found == recipes().end()) throw Reject(std::string("missing data for ") + id);
    Rng g(found->second.seed ^ 0x5DEECE66DULL);
    std::vector<T> out(n);
    if constexpr (std::is_integral<T>::value) gen_int(found->second, g, out);
    else gen_float(found->second, g, out);
    return out;
}

inline std::string escape(const std::string& text) {
    std::string out;
    for (char c : text) {
        if (c == '"' || c == '\\') { out += '\\'; out += c; }
        else if (static_cast<unsigned char>(c) < 0x20) out += ' ';
        else out += c;
    }
    return out;
}

struct Out {
    std::string data, parts;
    std::size_t total = 0;

    static void sep(std::string& s) { if (!s.empty()) s += ','; }

    void real(double d, int precision) {
        sep(data);
        if (d != d) data += "NaN";
        else if (std::isinf(d)) data += d > 0 ? "Infinity" : "-Infinity";
        else {
            char buffer[64];
            std::snprintf(buffer, sizeof buffer, "%.*g", precision, d);
            data += buffer;
        }
        ++total;
    }

    template <class T>
    void value(const T& x) {
        if constexpr (std::is_integral<T>::value) {
            sep(data);
            if constexpr (std::is_signed<T>::value) data += std::to_string(static_cast<long long>(x));
            else data += std::to_string(static_cast<unsigned long long>(x));
            ++total;
        } else {
            real(Conv<T>::to(x), sizeof(T) >= 8 ? 17 : 9);
        }
    }

    void part(const char* dtype, const std::vector<long long>& shape) {
        sep(parts);
        parts += "{\"dtype\":\"";
        parts += dtype;
        parts += "\",\"shape\":[";
        for (std::size_t i = 0; i < shape.size(); ++i) {
            if (i) parts += ',';
            parts += std::to_string(shape[i]);
        }
        parts += "]}";
    }

    template <class T>
    void add(const char* dtype, const std::vector<long long>& shape, const std::vector<T>& v) {
        part(dtype, shape);
        for (const T& x : v) value(x);
    }

    template <class T>
    void scalar(const char* dtype, const T& x) {
        part(dtype, {});
        value(x);
    }

    // Only the values: the leaves' dtypes and shapes are in the seed's IR, and
    // leaving them out lets different programs with equal results collide
    // (blackbox requires output entropy below input entropy for its seeds).
    // Set FUZZ3_CODEGEN_PARTS=1 in the environment to print them as well.
    void print() const {
        const char* with_parts = std::getenv("FUZZ3_CODEGEN_PARTS");
        if (with_parts && std::string(with_parts) == "1")
            std::printf("{\"type\":\"vector\",\"dtype\":\"mixed\",\"shape\":[%zu],\"data\":[%s],\"parts\":[%s]}\n",
                        total, data.c_str(), parts.c_str());
        else
            std::printf("{\"type\":\"vector\",\"dtype\":\"mixed\",\"shape\":[%zu],\"data\":[%s]}\n",
                        total, data.c_str());
    }
};

}  // namespace fz
"""

COMMON_MAIN = r"""
int main() {
    try {
        fz::load_recipes(std::cin);
        fz::Out out;
        fz_program(out);
        fz::finish();
        out.print();
        return 0;
    } catch (const fz::Reject& error) {
        std::fprintf(stderr, "{\"error\":\"rejected\",\"message\":\"%s\"}\n", fz::escape(error.what()).c_str());
        return 2;
    } catch (const std::exception& error) {
        std::fprintf(stderr, "{\"error\":\"library\",\"message\":\"%s\"}\n", fz::escape(error.what()).c_str());
        return 3;
    } catch (...) {
        std::fprintf(stderr, "{\"error\":\"library\",\"message\":\"unknown exception\"}\n");
        return 3;
    }
}
"""
