# Findings (ArrayFire 3.9.0, CPU backend, `fuzz3-worker:arrayfire-cpu`)

Build inside the container:

    g++ -std=c++17 -O1 -I/opt/arrayfire/include X.cpp -L/opt/arrayfire/lib \
        -Wl,-rpath,/opt/arrayfire/lib -lafcpu -o X

| File | Command | Observed |
| --- | --- | --- |
| `arrayfire_approx_nan_segfault.cpp` | `./X 1 nan 1` (approx1, AF_INTERP_LINEAR) / `./X 2 nan 2` (approx2, BILINEAR) | SIGSEGV. Methods 1,3,5,8 (1-D) and 2,6,7,9 (2-D) crash; NEAREST/LOWER, ±inf and huge positions do not |
| `arrayfire_svd_inf_hang.cpp` | `./X 16 1 inf` (16x16, one +inf) | never returns, at every size 4..127; `./X 16 1 nan` and `./X 16 1 big` return |

Not yet checked against upstream issues or newer ArrayFire releases, and not
yet tried on the CUDA backend.
