"""CUTLASS (2.x device API) grammar for the code generator.

Every GEMM hole is a template parameter, so each distinct choice instantiates
(and compiles) a different kernel:
* element types: f32, f64, f16 inputs with f32 accumulation / output;
* layouts of A, B and C/D (row- or column-major);
* threadblock / warp tile (the SM50 SIMT configurations CUTLASS ships);
* threadblock swizzle, serial split-K (with split_k_slices as data), epilogue.

alpha and beta are scalar *inputs*, so the value mutators reach the epilogue's
``beta == 0`` (source not read) fast path without recompiling.

The CPU build runs the same problem through ``cutlass::reference::host::Gemm``,
so a CPU and a GPU container can be compared with --replay-executors.
"""

from Fuzz3.codegen.core import P, Library, Op, sym

CTYPE = {"f16": "cutlass::half_t", "f32": "float", "f64": "double"}
LAYOUT = {"row": "cutlass::layout::RowMajor", "col": "cutlass::layout::ColumnMajor"}
# name -> (A/B dtype, C dtype, accumulator dtype)
ELEMENTS = {"f32": ("f32", "f32", "f32"), "f64": ("f64", "f64", "f64"),
            "f16_f32": ("f16", "f32", "f32"), "f16": ("f16", "f16", "f32")}
# Threadblock / warp shapes of CUTLASS's SM50 SIMT kernels (tools/library generator).
TILES = {
    "128x128_32x64": (128, 128, 8, 32, 64, 8),
    "128x64_64x32": (128, 64, 8, 64, 32, 8),
    "64x128_32x64": (64, 128, 8, 32, 64, 8),
    "64x64_32x64": (64, 64, 8, 32, 64, 8),
    "128x32_64x32": (128, 32, 8, 64, 32, 8),
    "32x128_32x64": (32, 128, 8, 32, 64, 8),
}
EPILOGUES = {"linear": 0, "relu": 1}

PRELUDE = r"""
#include <cutlass/cutlass.h>
#include <cutlass/numeric_types.h>
#include <cutlass/layout/matrix.h>
#include <cutlass/gemm/gemm.h>
#include <cutlass/tensor_ref.h>
#include <cutlass/epilogue/thread/linear_combination.h>
#include <cutlass/epilogue/thread/linear_combination_relu.h>
#include <cutlass/conv/conv2d_problem_size.h>
#include <cutlass/layout/tensor.h>
#ifdef FUZZ3_GPU
#include <cuda_runtime.h>
#include <cutlass/gemm/device/gemm.h>
#include <cutlass/gemm/device/gemm_batched.h>
#include <cutlass/gemm/device/gemm_splitk_parallel.h>
#include <cutlass/gemm/device/gemm_universal.h>
#include <cutlass/gemm/device/gemv.h>
#include <cutlass/gemm/kernel/gemv.h>
#include <cutlass/gemm/threadblock/threadblock_swizzle_streamk.h>
#include <cutlass/conv/kernel/default_conv2d_fprop.h>
#include <cutlass/conv/kernel/default_conv2d_dgrad.h>
#include <cutlass/conv/kernel/default_conv2d_wgrad.h>
#include <cutlass/conv/device/implicit_gemm_convolution.h>
#else
#include <cutlass/util/reference/host/gemm.h>
#include <cutlass/util/reference/host/convolution.h>
#endif

namespace fz {
template <> struct Fmt<cutlass::half_t> {
    static constexpr int mant = 10, emin = -14, emax = 15;
};
template <> struct Conv<cutlass::half_t> {
    static cutlass::half_t from(double d) { return cutlass::half_t(static_cast<float>(d)); }
    static double to(cutlass::half_t h) { return static_cast<double>(static_cast<float>(h)); }
};

// Logical row-major tensor of `b` matrices of r x c.
template <class T> struct Tensor {
    int b = 1, r = 0, c = 0;
    std::vector<T> v;
};

template <class T> Tensor<T> tensor(std::vector<T> v, int b, int r, int c) {
    Tensor<T> t;
    t.b = b; t.r = r; t.c = c; t.v = std::move(v);
    return t;
}

template <class L> constexpr bool is_row() { return std::is_same<L, cutlass::layout::RowMajor>::value; }
template <class L> int ld(int r, int c) { return is_row<L>() ? (c > 0 ? c : 1) : (r > 0 ? r : 1); }

template <class L, class T> std::vector<T> pack(const Tensor<T>& t) {
    std::vector<T> out(t.v.size());
    const std::size_t m = static_cast<std::size_t>(t.r) * t.c;
    for (int b = 0; b < t.b; ++b)
        for (int i = 0; i < t.r; ++i)
            for (int j = 0; j < t.c; ++j)
                out[b * m + (is_row<L>() ? i * t.c + j : j * t.r + i)] = t.v[b * m + i * t.c + j];
    return out;
}

template <class L, class T> void unpack(Tensor<T>& t, const std::vector<T>& packed) {
    t.v.resize(packed.size());
    const std::size_t m = static_cast<std::size_t>(t.r) * t.c;
    for (int b = 0; b < t.b; ++b)
        for (int i = 0; i < t.r; ++i)
            for (int j = 0; j < t.c; ++j)
                t.v[b * m + i * t.c + j] = packed[b * m + (is_row<L>() ? i * t.c + j : j * t.r + i)];
}

template <class T> void out_tensor(Out& out, const char* dtype, const Tensor<T>& t, int rank) {
    std::vector<long long> shape;
    if (rank == 3) shape.push_back(t.b);
    shape.push_back(t.r);
    if (rank >= 2) shape.push_back(t.c);
    out.add(dtype, shape, t.v);
}

// 4-D activation / filter tensor, packed NHWC (KRSC for filters) == row-major.
template <class T> struct Act {
    int n = 0, h = 0, w = 0, c = 0;
    std::vector<T> v;
};

template <class T> Act<T> act(std::vector<T> v, int n, int h, int w, int c) {
    Act<T> t;
    t.n = n; t.h = h; t.w = w; t.c = c; t.v = std::move(v);
    return t;
}

template <class T> void out_act(Out& out, const char* dtype, const Act<T>& t) {
    out.add(dtype, {t.n, t.h, t.w, t.c}, t.v);
}

template <class T>
cutlass::TensorRef<T, cutlass::layout::TensorNHWC> nhwc(T* p, const Act<typename std::remove_const<T>::type>& t) {
    return cutlass::TensorRef<T, cutlass::layout::TensorNHWC>(
        p, cutlass::layout::TensorNHWC::packed(cutlass::Tensor4DCoord(t.n, t.h, t.w, t.c)));
}

inline void check_shapes(int ak, int bk, int cm, int am, int cn, int bn, int ab, int bb, int cb) {
    if (ak != bk || cm != am || cn != bn || ab != bb || ab != cb) throw Reject("GEMM shape mismatch");
}

#ifdef FUZZ3_GPU
inline void cuda(cudaError_t status, const char* what) {
    if (status != cudaSuccess) throw std::runtime_error(std::string(what) + ": " + cudaGetErrorString(status));
}
inline void finish() {
    cuda(cudaDeviceSynchronize(), "synchronize");
    cuda(cudaGetLastError(), "last error");
}

template <class T> struct DevBuf {
    T* p = nullptr;
    std::size_t n = 0;
    explicit DevBuf(std::size_t count) : n(count) {
        if (n) cuda(cudaMalloc(reinterpret_cast<void**>(&p), n * sizeof(T)), "cudaMalloc");
    }
    explicit DevBuf(const std::vector<T>& h) : DevBuf(h.size()) {
        if (n) cuda(cudaMemcpy(p, h.data(), n * sizeof(T), cudaMemcpyHostToDevice), "copy to device");
    }
    ~DevBuf() { if (p) cudaFree(p); }
    DevBuf(const DevBuf&) = delete;
    DevBuf& operator=(const DevBuf&) = delete;
    std::vector<T> host() const {
        std::vector<T> h(n);
        if (n) cuda(cudaMemcpy(h.data(), p, n * sizeof(T), cudaMemcpyDeviceToHost), "copy to host");
        return h;
    }
};

inline void status(cutlass::Status s, const char* what, bool reject) {
    if (s == cutlass::Status::kSuccess) return;
    const std::string message = std::string(what) + ": " + cutlassGetStatusString(s);
    if (reject) throw Reject(message);
    throw std::runtime_error(message);
}

template <class EC, class EAcc, int EPI>
using Epilogue = typename std::conditional<EPI == 0,
    cutlass::epilogue::thread::LinearCombination<EC, 1, EAcc, EAcc>,
    cutlass::epilogue::thread::LinearCombinationRelu<EC, 1, EAcc, EAcc>>::type;
#else
inline void finish() {}

template <class EC> void relu(std::vector<EC>& v) {
    for (EC& x : v) if (Conv<EC>::to(x) < 0.0) x = Conv<EC>::from(0.0);
}

// Host reference for every GEMM flavour (the CPU build's differential twin).
template <class EA, class LA, class EB, class LB, class EC, class LC, class EAcc>
void ref_gemm(int M, int N, int K, EAcc alpha, EA* a, int lda, EB* b, int ldb, EAcc beta, EC* c, int ldc,
              EC* d) {
    cutlass::reference::host::Gemm<EA, LA, EB, LB, EC, LC, EAcc, EAcc> reference;
    reference({M, N, K}, alpha, {a, LA(lda)}, {b, LB(ldb)}, beta, {c, LC(ldc)}, {d, LC(ldc)});
}
#endif

template <class EA, class LA, class EB, class LB, class EC, class LC, class EAcc,
          int TM, int TN, int TK, int WM, int WN, int WK, int EPI, int SWZ, bool SERIAL>
Tensor<EC> gemm(const Tensor<EA>& A, const Tensor<EB>& B, const Tensor<EC>& C, EAcc alpha, EAcc beta,
                int split_k) {
    check_shapes(A.c, B.r, C.r, A.r, C.c, B.c, A.b, B.b, C.b);
    const int M = A.r, N = B.c, K = A.c;
    std::vector<EA> pa = pack<LA>(A);
    std::vector<EB> pb = pack<LB>(B);
    std::vector<EC> pc = pack<LC>(C);
    std::vector<EC> pd(pc.size());
    const int lda = ld<LA>(M, K), ldb = ld<LB>(K, N), ldc = ld<LC>(M, N);
#ifdef FUZZ3_GPU
    using Gemm = cutlass::gemm::device::Gemm<
        EA, LA, EB, LB, EC, LC, EAcc, cutlass::arch::OpClassSimt, cutlass::arch::Sm50,
        cutlass::gemm::GemmShape<TM, TN, TK>, cutlass::gemm::GemmShape<WM, WN, WK>,
        cutlass::gemm::GemmShape<1, 1, 1>, Epilogue<EC, EAcc, EPI>,
        cutlass::gemm::threadblock::GemmIdentityThreadblockSwizzle<SWZ>, 2, 1, 1, SERIAL>;
    DevBuf<EA> dA(pa);
    DevBuf<EB> dB(pb);
    DevBuf<EC> dC(pc), dD(pd.size());
    typename Gemm::Arguments args({M, N, K}, {dA.p, LA(lda)}, {dB.p, LB(ldb)}, {dC.p, LC(ldc)},
                                  {dD.p, LC(ldc)}, {alpha, beta}, split_k);
    Gemm op;
    status(op.can_implement(args), "can_implement", true);
    DevBuf<unsigned char> workspace(Gemm::get_workspace_size(args));
    status(op.initialize(args, workspace.p), "initialize", false);
    status(op(), "run", false);
    cuda(cudaDeviceSynchronize(), "GEMM");
    pd = dD.host();
#else
    (void)split_k;
    cutlass::reference::host::Gemm<EA, LA, EB, LB, EC, LC, EAcc, EAcc> reference;
    reference({M, N, K}, alpha, {pa.data(), LA(lda)}, {pb.data(), LB(ldb)}, beta,
              {pc.data(), LC(ldc)}, {pd.data(), LC(ldc)});
    if (EPI == 1) relu(pd);
#endif
    Tensor<EC> out;
    out.b = 1; out.r = M; out.c = N;
    unpack<LC>(out, pd);
    return out;
}

template <class EA, class LA, class EB, class LB, class EC, class LC, class EAcc,
          int TM, int TN, int TK, int WM, int WN, int WK, int EPI>
Tensor<EC> batched_gemm(const Tensor<EA>& A, const Tensor<EB>& B, const Tensor<EC>& C, EAcc alpha,
                        EAcc beta) {
    check_shapes(A.c, B.r, C.r, A.r, C.c, B.c, A.b, B.b, C.b);
    const int M = A.r, N = B.c, K = A.c, batches = A.b;
    std::vector<EA> pa = pack<LA>(A);
    std::vector<EB> pb = pack<LB>(B);
    std::vector<EC> pc = pack<LC>(C);
    std::vector<EC> pd(pc.size());
    const int lda = ld<LA>(M, K), ldb = ld<LB>(K, N), ldc = ld<LC>(M, N);
    const long long sa = 1LL * M * K, sb = 1LL * K * N, sc = 1LL * M * N;
#ifdef FUZZ3_GPU
    using Gemm = cutlass::gemm::device::GemmBatched<
        EA, LA, EB, LB, EC, LC, EAcc, cutlass::arch::OpClassSimt, cutlass::arch::Sm50,
        cutlass::gemm::GemmShape<TM, TN, TK>, cutlass::gemm::GemmShape<WM, WN, WK>,
        cutlass::gemm::GemmShape<1, 1, 1>, Epilogue<EC, EAcc, EPI>,
        cutlass::gemm::threadblock::GemmBatchedIdentityThreadblockSwizzle, 2, 1, 1>;
    DevBuf<EA> dA(pa);
    DevBuf<EB> dB(pb);
    DevBuf<EC> dC(pc), dD(pd.size());
    typename Gemm::Arguments args({M, N, K}, {dA.p, LA(lda)}, sa, {dB.p, LB(ldb)}, sb,
                                  {dC.p, LC(ldc)}, sc, {dD.p, LC(ldc)}, sc, {alpha, beta}, batches);
    Gemm op;
    status(op.can_implement(args), "can_implement", true);
    status(op(args), "run", false);
    cuda(cudaDeviceSynchronize(), "batched GEMM");
    pd = dD.host();
#else
    cutlass::reference::host::Gemm<EA, LA, EB, LB, EC, LC, EAcc, EAcc> reference;
    for (int b = 0; b < batches; ++b)
        reference({M, N, K}, alpha, {pa.data() + b * sa, LA(lda)}, {pb.data() + b * sb, LB(ldb)}, beta,
                  {pc.data() + b * sc, LC(ldc)}, {pd.data() + b * sc, LC(ldc)});
    if (EPI == 1) relu(pd);
#endif
    Tensor<EC> out;
    out.b = batches; out.r = M; out.c = N;
    unpack<LC>(out, pd);
    return out;
}
template <class EA, class LA, class EB, class LB, class EC, class LC, class EAcc,
          int TM, int TN, int TK, int WM, int WN, int WK, int EPI>
Tensor<EC> gemm_splitk_parallel(const Tensor<EA>& A, const Tensor<EB>& B, const Tensor<EC>& C, EAcc alpha,
                                EAcc beta, int split_k) {
    check_shapes(A.c, B.r, C.r, A.r, C.c, B.c, A.b, B.b, C.b);
    const int M = A.r, N = B.c, K = A.c;
    std::vector<EA> pa = pack<LA>(A);
    std::vector<EB> pb = pack<LB>(B);
    std::vector<EC> pc = pack<LC>(C), pd(pc.size());
    const int lda = ld<LA>(M, K), ldb = ld<LB>(K, N), ldc = ld<LC>(M, N);
#ifdef FUZZ3_GPU
    using Gemm = cutlass::gemm::device::GemmSplitKParallel<
        EA, LA, EB, LB, EC, LC, EAcc, cutlass::arch::OpClassSimt, cutlass::arch::Sm50,
        cutlass::gemm::GemmShape<TM, TN, TK>, cutlass::gemm::GemmShape<WM, WN, WK>,
        cutlass::gemm::GemmShape<1, 1, 1>, Epilogue<EC, EAcc, EPI>>;
    DevBuf<EA> dA(pa);
    DevBuf<EB> dB(pb);
    DevBuf<EC> dC(pc), dD(pd.size());
    typename Gemm::Arguments args({M, N, K}, {dA.p, LA(lda)}, {dB.p, LB(ldb)}, {dC.p, LC(ldc)},
                                  {dD.p, LC(ldc)}, {alpha, beta}, split_k);
    Gemm op;
    status(op.can_implement(args), "can_implement", true);
    DevBuf<unsigned char> workspace(Gemm::get_workspace_size(args));
    status(op.initialize(args, workspace.p), "initialize", false);
    status(op(), "run", false);
    cuda(cudaDeviceSynchronize(), "split-K parallel GEMM");
    pd = dD.host();
#else
    (void)split_k;
    ref_gemm<EA, LA, EB, LB, EC, LC, EAcc>(M, N, K, alpha, pa.data(), lda, pb.data(), ldb, beta, pc.data(), ldc,
                                           pd.data());
    if (EPI == 1) relu(pd);
#endif
    Tensor<EC> out;
    out.r = M; out.c = N;
    unpack<LC>(out, pd);
    return out;
}

// SWZ: 1/2/8 = GemmIdentityThreadblockSwizzle<SWZ>, 0 = stream-K.
template <class EA, class LA, class EB, class LB, class EC, class LC, class EAcc,
          int TM, int TN, int TK, int WM, int WN, int WK, int EPI, int SWZ>
Tensor<EC> gemm_universal(const Tensor<EA>& A, const Tensor<EB>& B, const Tensor<EC>& C, EAcc alpha, EAcc beta,
                          int split) {
    check_shapes(A.c, B.r, C.r, A.r, C.c, B.c, A.b, B.b, C.b);
    const int M = A.r, N = B.c, K = A.c;
    std::vector<EA> pa = pack<LA>(A);
    std::vector<EB> pb = pack<LB>(B);
    std::vector<EC> pc = pack<LC>(C), pd(pc.size());
    const int lda = ld<LA>(M, K), ldb = ld<LB>(K, N), ldc = ld<LC>(M, N);
#ifdef FUZZ3_GPU
    using Swizzle = typename std::conditional<SWZ == 0, cutlass::gemm::threadblock::ThreadblockSwizzleStreamK,
        cutlass::gemm::threadblock::GemmIdentityThreadblockSwizzle<(SWZ > 0 ? SWZ : 1)>>::type;
    using Gemm = cutlass::gemm::device::GemmUniversal<
        EA, LA, EB, LB, EC, LC, EAcc, cutlass::arch::OpClassSimt, cutlass::arch::Sm50,
        cutlass::gemm::GemmShape<TM, TN, TK>, cutlass::gemm::GemmShape<WM, WN, WK>,
        cutlass::gemm::GemmShape<1, 1, 1>, Epilogue<EC, EAcc, EPI>, Swizzle, 2, 1, 1>;
    DevBuf<EA> dA(pa);
    DevBuf<EB> dB(pb);
    DevBuf<EC> dC(pc), dD(pd.size());
    typename Gemm::Arguments args(cutlass::gemm::GemmUniversalMode::kGemm, {M, N, K}, split, {alpha, beta},
                                  dA.p, dB.p, dC.p, dD.p, 0, 0, 0, 0, lda, ldb, ldc, ldc);
    Gemm op;
    status(op.can_implement(args), "can_implement", true);
    DevBuf<unsigned char> workspace(Gemm::get_workspace_size(args));
    status(op.initialize(args, workspace.p), "initialize", false);
    status(op(), "run", false);
    cuda(cudaDeviceSynchronize(), "universal GEMM");
    pd = dD.host();
#else
    (void)split;
    ref_gemm<EA, LA, EB, LB, EC, LC, EAcc>(M, N, K, alpha, pa.data(), lda, pb.data(), ldb, beta, pc.data(), ldc,
                                           pd.data());
    if (EPI == 1) relu(pd);
#endif
    Tensor<EC> out;
    out.r = M; out.c = N;
    unpack<LC>(out, pd);
    return out;
}

// y = alpha * A x + beta * c   (x and c are vectors stored as r x 1 tensors)
template <class EA, class LA, class EC, class EAcc, int EPI, int THREADS, int PER_ROW>
Tensor<EC> gemv(const Tensor<EA>& A, const Tensor<EA>& x, const Tensor<EC>& c, EAcc alpha, EAcc beta) {
    if (A.c != x.r || A.r != c.r) throw Reject("GEMV shape mismatch");
    const int M = A.r, K = A.c;
    std::vector<EA> pa = pack<LA>(A);
    std::vector<EA> px = x.v;
    std::vector<EC> pc = c.v, pd(pc.size());
    const int lda = ld<LA>(M, K);
#ifdef FUZZ3_GPU
    using Gemv = cutlass::gemm::device::Gemv<cutlass::gemm::kernel::Gemv<
        EA, LA, EA, EC, EAcc, Epilogue<EC, EAcc, EPI>, 1, THREADS, PER_ROW>>;
    DevBuf<EA> dA(pa), dX(px);
    DevBuf<EC> dC(pc), dD(pd.size());
    typename Gemv::Arguments args({M, K}, 1, {alpha, beta}, {dA.p, LA(lda)}, dX.p, dC.p, dD.p, 0, 0, 0, 0);
    Gemv op;
    status(op.can_implement(args), "can_implement", true);
    status(op.initialize(args), "initialize", false);
    status(op(), "run", false);
    cuda(cudaDeviceSynchronize(), "GEMV");
    pd = dD.host();
#else
    using Col = cutlass::layout::ColumnMajor;
    ref_gemm<EA, LA, EA, Col, EC, Col, EAcc>(M, 1, K, alpha, pa.data(), lda, px.data(), K > 0 ? K : 1, beta,
                                             pc.data(), M > 0 ? M : 1, pd.data());
    if (EPI == 1) relu(pd);
#endif
    Tensor<EC> out;
    out.r = M; out.c = 1; out.v = pd;
    return out;
}

// Implicit-GEMM convolution.  KIND 0 fprop (A=x, B=w, C=y), 1 dgrad (A=dy, B=w,
// C=dx), 2 wgrad (A=dy, B=x, C=dw).  ITER 0 analytic / 1 optimized iterators,
// STRIDED 1 = StrideSupport::kStrided (strided dgrad uses its own swizzle).
template <int KIND, class EA, class EB, class EC, class EAcc, int TM, int TN, int TK, int WM, int WN, int WK,
          int EPI, int ITER, int STRIDED>
Act<EC> conv2d(const Act<EA>& A, const Act<EB>& B, const Act<EC>& C, EAcc alpha, EAcc beta, int ph, int pw,
               int sh, int sw, int dh, int dw, bool cross_correlation) {
    int N, H, W, Cc, K, R, S, P, Q;
    if (KIND == 0) { N = A.n; H = A.h; W = A.w; Cc = A.c; K = B.n; R = B.h; S = B.w; P = C.h; Q = C.w; }
    else if (KIND == 1) { N = A.n; P = A.h; Q = A.w; K = A.c; R = B.h; S = B.w; Cc = B.c; H = C.h; W = C.w; }
    else { N = A.n; P = A.h; Q = A.w; K = A.c; H = B.h; W = B.w; Cc = B.c; R = C.h; S = C.w; }
    const auto mode = cross_correlation ? cutlass::conv::Mode::kCrossCorrelation : cutlass::conv::Mode::kConvolution;
    cutlass::conv::Conv2dProblemSize problem(N, H, W, Cc, K, R, S, P, Q, ph, pw, sh, sw, dh, dw, mode, 1, 1);
    std::vector<EC> d(C.v.size());
    using Layout = cutlass::layout::TensorNHWC;
#ifdef FUZZ3_GPU
    using Epi = Epilogue<EC, EAcc, EPI>;
    using TB = cutlass::gemm::GemmShape<TM, TN, TK>;
    using WS = cutlass::gemm::GemmShape<WM, WN, WK>;
    using IS = cutlass::gemm::GemmShape<1, 1, 1>;
    constexpr auto iterator = ITER ? cutlass::conv::IteratorAlgorithm::kOptimized
                                   : cutlass::conv::IteratorAlgorithm::kAnalytic;
    constexpr auto stride = STRIDED ? cutlass::conv::StrideSupport::kStrided : cutlass::conv::StrideSupport::kUnity;
    using Identity = cutlass::gemm::threadblock::GemmIdentityThreadblockSwizzle<1>;
    using Kernel = typename std::conditional<KIND == 0,
        typename cutlass::conv::kernel::DefaultConv2dFprop<EA, Layout, EB, Layout, EC, Layout, EAcc,
            cutlass::arch::OpClassSimt, cutlass::arch::Sm50, TB, WS, IS, Epi, Identity, 2,
            cutlass::arch::OpMultiplyAdd, iterator, stride, 1, 1>::Kernel,
        typename std::conditional<KIND == 1,
            typename cutlass::conv::kernel::DefaultConv2dDgrad<EA, Layout, EB, Layout, EC, Layout, EAcc,
                cutlass::arch::OpClassSimt, cutlass::arch::Sm50, TB, WS, IS, Epi,
                typename std::conditional<STRIDED != 0,
                    cutlass::conv::threadblock::StridedDgradIdentityThreadblockSwizzle<1>, Identity>::type, 2,
                cutlass::arch::OpMultiplyAdd, iterator, stride, 1, 1>::Kernel,
            typename cutlass::conv::kernel::DefaultConv2dWgrad<EA, Layout, EB, Layout, EC, Layout, EAcc,
                cutlass::arch::OpClassSimt, cutlass::arch::Sm50, TB, WS, IS, Epi, Identity, 2,
                cutlass::arch::OpMultiplyAdd, iterator, stride, 1, 1>::Kernel>::type>::type;
    using Conv = cutlass::conv::device::ImplicitGemmConvolution<Kernel>;
    DevBuf<EA> dA(A.v);
    DevBuf<EB> dB(B.v);
    DevBuf<EC> dC(C.v), dD(C.v.size());
    typename Conv::Arguments args(problem, nhwc(dA.p, A), nhwc(dB.p, B), nhwc(dC.p, C), nhwc(dD.p, C),
                                  {alpha, beta});
    Conv op;
    status(op.can_implement(args), "can_implement", true);
    DevBuf<unsigned char> workspace(Conv::get_workspace_size(args));
    status(op.initialize(args, workspace.p), "initialize", false);
    status(op(), "run", false);
    cuda(cudaDeviceSynchronize(), "convolution");
    d = dD.host();
#else
    std::vector<EA> a = A.v;
    std::vector<EB> b = B.v;
    std::vector<EC> c = C.v;
    if (KIND == 0)
        cutlass::reference::host::Conv2dFprop<EA, Layout, EB, Layout, EC, Layout, EAcc, EAcc>(
            problem, nhwc(a.data(), A), nhwc(b.data(), B), nhwc(c.data(), C), nhwc(d.data(), C), alpha, beta);
    else if (KIND == 1)
        cutlass::reference::host::Conv2dDgrad<EA, Layout, EB, Layout, EC, Layout, EAcc, EAcc>(
            problem, nhwc(a.data(), A), nhwc(b.data(), B), nhwc(c.data(), C), nhwc(d.data(), C), alpha, beta);
    else
        cutlass::reference::host::Conv2dWgrad<EA, Layout, EB, Layout, EC, Layout, EAcc, EAcc>(
            problem, nhwc(a.data(), A), nhwc(b.data(), B), nhwc(c.data(), C), nhwc(d.data(), C), alpha, beta);
    if (EPI == 1) relu(d);
#endif
    Act<EC> out = C;
    out.v = d;
    return out;
}
}  // namespace fz
"""


def _tvars(a):
    ea, ec, eacc = ELEMENTS[a["elements"]]
    return {"A": (ea,), "C": (ec,), "S": (eacc,)}


def _template_args(e, with_tail=True):
    ea, ec, eacc = ELEMENTS[e.a["elements"]]
    tile = ", ".join(map(str, TILES[e.a["tile"]]))
    args = [CTYPE[ea], LAYOUT[e.a["la"]], CTYPE[ea], LAYOUT[e.a["lb"]], CTYPE[ec],
            LAYOUT[e.a["lc"]], CTYPE[eacc], tile, str(EPILOGUES[e.a["epilogue"]])]
    return ", ".join(args)


COMMON_ATTRS = {"elements": tuple(ELEMENTS), "la": tuple(LAYOUT), "lb": tuple(LAYOUT),
                "lc": tuple(LAYOUT), "tile": tuple(TILES), "epilogue": tuple(EPILOGUES)}

OPS = {}


def op(**kwargs):
    spec = Op(**kwargs)
    OPS[spec.name] = spec
    return spec


op(name="gemm",
   # k = 0 is legal (D = beta * C); m and n must be positive (checked below).
   params=[P("a", "m k", tvar="A", dyn_ok=False, min_extent=0),
           P("b", "k n", tvar="A", dyn_ok=False, min_extent=0),
           P("c", "m n", tvar="C", dyn_ok=False, min_extent=0),
           P("alpha", "", tvar="S", fresh=True), P("beta", "", tvar="S", fresh=True)],
   tvars=_tvars,
   attrs=dict(COMMON_ATTRS, swizzle=(1, 2, 4, 8), split_k=(1, 2, 3, 4, 7, 16),
              serial=(False, True)),
   check=lambda a, D, tv: (a["split_k"] == 1 or a["serial"]) and D["m"] >= 1 and D["n"] >= 1,
   cost=lambda a, D: D["m"] * D["n"] * max(D["k"], 1),
   outs=lambda a, S, tv: [(tv["C"], (S["m"], S["n"]), frozenset())], rule="arith",
   emit=lambda e: (f"auto {e.o[0]} = fz::gemm<{_template_args(e)}, {e.a['swizzle']}, "
                   f"{'true' if e.a['serial'] else 'false'}>({e.x[0]}, {e.x[1]}, {e.x[2]}, "
                   f"{e.x[3]}, {e.x[4]}, {e.a['split_k']});"),
   weight=3)

op(name="batched_gemm",
   params=[P("a", "b m k", tvar="A", dyn_ok=False, min_extent=0),
           P("b", "b k n", tvar="A", dyn_ok=False, min_extent=0),
           P("c", "b m n", tvar="C", dyn_ok=False, min_extent=0),
           P("alpha", "", tvar="S", fresh=True), P("beta", "", tvar="S", fresh=True)],
   tvars=_tvars, attrs=dict(COMMON_ATTRS),
   check=lambda a, D, tv: D["m"] >= 1 and D["n"] >= 1 and D["b"] >= 1,
   cost=lambda a, D: D["b"] * D["m"] * D["n"] * max(D["k"], 1),
   outs=lambda a, S, tv: [(tv["C"], (S["b"], S["m"], S["n"]), frozenset())], rule="arith",
   emit=lambda e: (f"auto {e.o[0]} = fz::batched_gemm<{_template_args(e)}>({e.x[0]}, {e.x[1]}, "
                   f"{e.x[2]}, {e.x[3]}, {e.x[4]});"),
   weight=1.5)


op(name="gemm_splitk_parallel",
   params=[P("a", "m k", tvar="A", dyn_ok=False, min_extent=0),
           P("b", "k n", tvar="A", dyn_ok=False, min_extent=0),
           P("c", "m n", tvar="C", dyn_ok=False, min_extent=0),
           P("alpha", "", tvar="S", fresh=True), P("beta", "", tvar="S", fresh=True)],
   tvars=_tvars, attrs=dict(COMMON_ATTRS, split_k=(1, 2, 3, 5, 8, 16)),
   check=lambda a, D, tv: D["m"] >= 1 and D["n"] >= 1,
   cost=lambda a, D: D["m"] * D["n"] * max(D["k"], 1),
   outs=lambda a, S, tv: [(tv["C"], (S["m"], S["n"]), frozenset())], rule="arith",
   emit=lambda e: (f"auto {e.o[0]} = fz::gemm_splitk_parallel<{_template_args(e)}>({e.x[0]}, {e.x[1]}, "
                   f"{e.x[2]}, {e.x[3]}, {e.x[4]}, {e.a['split_k']});"),
   weight=1.5)

UNIVERSAL_SWIZZLES = {"identity1": 1, "identity2": 2, "identity8": 8, "streamk": 0}
op(name="gemm_universal",
   params=[P("a", "m k", tvar="A", dyn_ok=False, min_extent=0),
           P("b", "k n", tvar="A", dyn_ok=False, min_extent=0),
           P("c", "m n", tvar="C", dyn_ok=False, min_extent=0),
           P("alpha", "", tvar="S", fresh=True), P("beta", "", tvar="S", fresh=True)],
   tvars=_tvars, attrs=dict(COMMON_ATTRS, swizzle=tuple(UNIVERSAL_SWIZZLES), split=(1, 2, 3, 8)),
   check=lambda a, D, tv: D["m"] >= 1 and D["n"] >= 1,
   cost=lambda a, D: D["m"] * D["n"] * max(D["k"], 1),
   outs=lambda a, S, tv: [(tv["C"], (S["m"], S["n"]), frozenset())], rule="arith",
   emit=lambda e: (f"auto {e.o[0]} = fz::gemm_universal<{_template_args(e)}, "
                   f"{UNIVERSAL_SWIZZLES[e.a['swizzle']]}>({e.x[0]}, {e.x[1]}, {e.x[2]}, {e.x[3]}, {e.x[4]}, "
                   f"{e.a['split']});"),
   weight=2)

GEMV_THREADS = ((0, 0), (32, 1), (32, 4), (128, 8), (256, 16), (64, 32), (128, 0))
op(name="gemv",
   params=[P("a", "m k", tvar="A", dyn_ok=False, min_extent=0), P("x", "k", tvar="A", dyn_ok=False, min_extent=0),
           P("c", "m", tvar="C", dyn_ok=False), P("alpha", "", tvar="S", fresh=True),
           P("beta", "", tvar="S", fresh=True)],
   tvars=_tvars, attrs={"elements": tuple(ELEMENTS), "la": tuple(LAYOUT), "epilogue": tuple(EPILOGUES),
                        "threads": GEMV_THREADS},
   cost=lambda a, D: D["m"] * max(D["k"], 1),
   outs=lambda a, S, tv: [(tv["C"], (S["m"],), frozenset())], rule="arith",
   emit=lambda e: (f"auto {e.o[0]} = fz::gemv<{CTYPE[ELEMENTS[e.a['elements']][0]]}, {LAYOUT[e.a['la']]}, "
                   f"{CTYPE[ELEMENTS[e.a['elements']][1]]}, {CTYPE[ELEMENTS[e.a['elements']][2]]}, "
                   f"{EPILOGUES[e.a['epilogue']]}, {e.a['threads'][0]}, {e.a['threads'][1]}>("
                   f"{e.x[0]}, {e.x[1]}, {e.x[2]}, {e.x[3]}, {e.x[4]});"),
   weight=1.5)

# ---- implicit-GEMM convolution (NHWC) ----
CONV_PADS = ((0, 0), (1, 1), (2, 0), (0, 3))
CONV_STRIDES = ((1, 1), (2, 2), (1, 3), (3, 2))
CONV_DILATIONS = ((1, 1), (2, 2), (1, 2))
CONV_ATTRS = {"elements": tuple(ELEMENTS), "tile": tuple(TILES), "epilogue": tuple(EPILOGUES),
              "pad": CONV_PADS, "stride": CONV_STRIDES, "dilation": CONV_DILATIONS,
              "mode": ("cross_correlation", "convolution"), "iterator": ("analytic", "optimized"),
              "stride_support": ("strided", "unity")}


def _out_extent(a, axis, size, filt):
    """Output extent template: (size + 2*pad - dilation*(filter-1) - 1) // stride + 1."""
    pad, stride, dilation = a["pad"][axis], a["stride"][axis], a["dilation"][axis]
    return "({%s}+%d-%d*({%s}-1)-1)//%d+1" % (size, 2 * pad, dilation, filt, stride)


def _out_int(a, axis, size, filt):
    pad, stride, dilation = a["pad"][axis], a["stride"][axis], a["dilation"][axis]
    return (size + 2 * pad - dilation * (filt - 1) - 1) // stride + 1


def _conv_check(a, D, tv):
    return a["stride_support"] == "strided" or tuple(a["stride"]) == (1, 1)


def _conv_cost(a, D):
    P = max(_out_int(a, 0, D["H"], D["R"]), 1)
    Q = max(_out_int(a, 1, D["W"], D["S"]), 1)
    return D["N"] * P * Q * D["K"] * D["R"] * D["S"] * D["C"]


def _dy(a):
    return P("dy", ["N", _out_extent(a, 0, "H", "R"), _out_extent(a, 1, "W", "S"), "K"], tvar="A",
             dyn_ok=False)


def _conv_emit(kind, A, B, C):
    def emit(e):
        ea, ec, eacc = ELEMENTS[e.a["elements"]]
        tile = ", ".join(map(str, TILES[e.a["tile"]]))
        (ph, pw), (sh, sw), (dh, dw) = e.a["pad"], e.a["stride"], e.a["dilation"]
        return (f"auto {e.o[0]} = fz::conv2d<{kind}, {CTYPE[ea]}, {CTYPE[ea]}, {CTYPE[ec]}, {CTYPE[eacc]}, {tile}, "
                f"{EPILOGUES[e.a['epilogue']]}, {int(e.a['iterator'] == 'optimized')}, "
                f"{int(e.a['stride_support'] == 'strided')}>({e.x[A]}, {e.x[B]}, {e.x[C]}, {e.x[3]}, {e.x[4]}, "
                f"{ph}, {pw}, {sh}, {sw}, {dh}, {dw}, {'true' if e.a['mode'] == 'cross_correlation' else 'false'});")
    return emit


SCALARS = [P("alpha", "", tvar="S", fresh=True), P("beta", "", tvar="S", fresh=True)]
# Extent menus: images around warp/tile edges, small filters, channel counts near 32.
SPATIAL = (1, 2, 3, 4, 5, 7, 8, 9, 13, 15, 16, 17, 31, 32, 33)
CONV_HINTS = {"N": (1, 2, 3, 5), "H": SPATIAL, "W": SPATIAL, "C": (1, 2, 3, 4, 7, 8, 9, 16, 31, 32, 33),
              "K": (1, 2, 3, 4, 7, 8, 9, 16, 31, 32, 33), "R": (1, 2, 3, 4, 5, 7), "S": (1, 2, 3, 4, 5, 7)}

op(name="conv2d_fprop",
   params=lambda a: [P("x", "N H W C", tvar="A", dyn_ok=False, hints=CONV_HINTS), P("w", "K R S C", tvar="A", dyn_ok=False, hints=CONV_HINTS),
                     P("y", ["N", _out_extent(a, 0, "H", "R"), _out_extent(a, 1, "W", "S"), "K"], tvar="C",
                       dyn_ok=False)] + SCALARS,
   tvars=_tvars, attrs=CONV_ATTRS, check=_conv_check, cost=_conv_cost,
   outs=lambda a, S, tv: [(tv["C"], (S["N"], sym(_out_extent(a, 0, "H", "R"), S),
                                     sym(_out_extent(a, 1, "W", "S"), S), S["K"]), frozenset())],
   rule="arith", emit=_conv_emit(0, 0, 1, 2), weight=2)

op(name="conv2d_dgrad",
   params=lambda a: [P("dx", "N H W C", tvar="C", dyn_ok=False, hints=CONV_HINTS), P("w", "K R S C", tvar="A", dyn_ok=False, hints=CONV_HINTS),
                     _dy(a)] + SCALARS,
   tvars=_tvars, attrs=CONV_ATTRS, check=_conv_check, cost=_conv_cost,
   outs=lambda a, S, tv: [(tv["C"], (S["N"], S["H"], S["W"], S["C"]), frozenset())],
   rule="arith", emit=_conv_emit(1, 2, 1, 0), weight=1.5)

op(name="conv2d_wgrad",
   params=lambda a: [P("x", "N H W C", tvar="A", dyn_ok=False, hints=CONV_HINTS), P("dw", "K R S C", tvar="C", dyn_ok=False, hints=CONV_HINTS),
                     _dy(a)] + SCALARS,
   tvars=_tvars, attrs=CONV_ATTRS, check=_conv_check, cost=_conv_cost,
   outs=lambda a, S, tv: [(tv["C"], (S["K"], S["R"], S["S"], S["C"]), frozenset())],
   rule="arith", emit=_conv_emit(2, 2, 0, 1), weight=1.5)


def emit_input(library, var, dtype, extents):
    t = library.ctype[dtype]
    if not extents:
        return f"{t} {var} = fz::gen<{t}>(\"{var}\", 1)[0];"
    if len(extents) == 4:
        return (f"fz::Act<{t}> {var} = fz::act(fz::gen<{t}>(\"{var}\", {' * '.join(extents)}), "
                f"{', '.join(extents)});")
    b, r, c = {1: ["1", extents[0], "1"], 2: ["1"] + list(extents), 3: list(extents)}[len(extents)]
    return (f"fz::Tensor<{t}> {var} = fz::tensor(fz::gen<{t}>(\"{var}\", {b} * {r} * {c}), "
            f"{b}, {r}, {c});")


def emit_output(library, var, vtype):
    if not vtype.shape:
        return f"fz_out.scalar(\"{vtype.dtype}\", {var});"
    if len(vtype.shape) == 4:
        return f"fz::out_act(fz_out, \"{vtype.dtype}\", {var});"
    return f"fz::out_tensor(fz_out, \"{vtype.dtype}\", {var}, {len(vtype.shape)});"


LIBRARY = Library(
    name="cutlass", ops=OPS, ctype=CTYPE, input_dtypes=("f16", "f32", "f64"), prelude=PRELUDE,
    emit_input=emit_input, emit_output=emit_output, allow_zero_dims=True,
)
