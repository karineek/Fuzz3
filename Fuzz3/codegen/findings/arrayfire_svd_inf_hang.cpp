// ArrayFire af::svd on a matrix containing +inf: returns for tiny n, hangs for larger n?
#include <arrayfire.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <vector>
int main(int argc, char** argv) {
    const int n = std::atoi(argv[1]);
    const int count = std::atoi(argv[2]);           // how many entries to poison
    const char* kind = argv[3];                     // inf | nan | big
    const float bad = !std::strcmp(kind, "inf") ? std::numeric_limits<float>::infinity()
                    : !std::strcmp(kind, "nan") ? std::numeric_limits<float>::quiet_NaN() : 3e38f;
    std::vector<float> h(static_cast<size_t>(n) * n);
    unsigned s = 12345;
    for (float& v : h) { s = s * 1103515245u + 12345u; v = (s >> 8) / 16777216.0f - 0.5f; }
    for (int i = 0; i < count; ++i) h[(static_cast<size_t>(i) * 7919) % h.size()] = bad;
    af::array a(n, n, h.data()), u, sv, vt;
    af::svd(u, sv, vt, a);
    af::sync();
    std::printf("returned\n");
}
