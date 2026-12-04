// Minimal repro: ArrayFire approx1/approx2 with non-finite positions.
#include <arrayfire.h>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <vector>
int main(int argc, char** argv) {
    const float pos_value = std::strcmp(argv[2], "nan") == 0 ? std::numeric_limits<float>::quiet_NaN()
                          : std::strcmp(argv[2], "inf") == 0 ? std::numeric_limits<float>::infinity()
                          : std::strcmp(argv[2], "-inf") == 0 ? -std::numeric_limits<float>::infinity()
                          : std::strtof(argv[2], nullptr);
    const int method = std::atoi(argv[3]);
    const bool two_d = std::strcmp(argv[1], "2") == 0;
    std::vector<float> in(25, 1.0f), pos(4, 1.0f);
    pos[1] = pos_value;
    af::array a = two_d ? af::array(5, 5, in.data()) : af::array(5, in.data());
    af::array p(4, pos.data());
    af::array out = two_d ? af::approx2(a, p, af::constant(1.0f, 4), (af::interpType)method, 0.0f)
                          : af::approx1(a, p, (af::interpType)method, 0.0f);
    std::vector<float> host(out.elements());
    out.host(host.data());
    std::printf("ok:");
    for (float v : host) std::printf(" %g", v);
    std::printf("\n");
}
