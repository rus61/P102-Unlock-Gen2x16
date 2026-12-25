// Small CUDA context + pinned H2D/D2H bandwidth + kernel smoke test for P102 review.
//
// Usage:
//   cuda_bw <legacy_index_hint> <MiB> <iters> <sysfs_bdf> [hold_seconds]
//           [min_seconds_per_direction] [progress_seconds]
//   cuda_bw <cuda_ordinal> <MiB> <iters> [hold_seconds] ...
//
// IMPORTANT: when sysfs_bdf is supplied it is authoritative.  The tool
// enumerates CUDA devices, matches the PCI domain/bus/device against that BDF,
// and runs on the matching CUDA ordinal.  The first numeric argument is kept
// only for command-line backward compatibility (it is a hint, not a selector).
// This avoids the old bug where "cuda_bw 0 ... 0000:c4:00.0" still tested
// CUDA device 0 (51:00.0) while reading sysfs counters from c4:00.0.
// New optional arguments for long-duration tests:
//   min_seconds_per_direction  each of the H2D and D2H phases runs for at least
//                              this many seconds (0 = iteration count only).
//                              With iters>0 AND seconds>0, both limits must be met.
//                              Use iters=0 to run purely by time.
//                              Total test time is about 2 * seconds + warmup/checks.
//   progress_seconds           print progress and sample the link periodically
//                              (default 10 seconds for timed runs; final summary always printed).
//
// Examples:
//   cuda_bw 0 128 10 0000:51:00.0 0                  # old short test
//   cuda_bw 0 128 0 0000:51:00.0 0 300 15            # ~10 min total: 5 min H2D + 5 min D2H
//   cuda_bw 0 256 0 0000:51:00.0 60 1800 60          # ~1 hour copies + 60 s idle hold
#include <cuda_runtime.h>
#include <chrono>
#include <cstdio>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <string>
#include <thread>
#include <vector>

#define CK(call) do { cudaError_t e = (call); if (e != cudaSuccess) { \
    std::printf("CUDA ERROR %s at %s:%d: %s\n", #call, __FILE__, __LINE__, cudaGetErrorString(e)); \
    std::fflush(stdout); std::exit(2); } } while (0)

__global__ void touch_kernel(uint32_t* p, size_t n) {
    size_t i = (size_t)blockIdx.x * blockDim.x + threadIdx.x;
    if (i < n) p[i] ^= 0x5A5A5A5Au;
}

static std::string sysread(const std::string& path) {
    std::ifstream f(path);
    std::string s;
    if (!f) return "?";
    std::getline(f, s);
    while (!s.empty() && (s.back() == '\n' || s.back() == '\r' || s.back() == ' ')) s.pop_back();
    return s;
}

struct DirStats {
    long long count = 0;
    double seconds = 0.0;
    double gb_decimal = 0.0;
    long long link_samples = 0;
    long long off_speed = 0;
    long long off_width_expected = 0;
};

struct BdfId {
    unsigned domain, bus, device, function;
};

static bool parse_bdf(const std::string& text, BdfId& out) {
    unsigned d = 0, b = 0, f = 0, fn = 0;
    if (std::sscanf(text.c_str(), "%x:%x:%x.%u", &d, &b, &f, &fn) != 4) return false;
    if (d > 0xFFFFu || b > 0xFFu || f > 0x1Fu || fn > 7u) return false;
    out = BdfId{d, b, f, fn};
    return true;
}

static std::string lower_bdf(const std::string& text) {
    std::string out = text;
    for (char& c : out) {
        if (c >= 'A' && c <= 'F') c = (char)(c - 'A' + 'a');
    }
    return out;
}

// Returns CUDA ordinal whose PCI identity equals bdf, or -1 if absent.
static int resolve_cuda_ordinal_by_bdf(const BdfId& bdf, int* count_out = nullptr) {
    int count = 0;
    cudaError_t err = cudaGetDeviceCount(&count);
    if (err != cudaSuccess) {
        std::printf("CUDA ERROR cudaGetDeviceCount: %s\n", cudaGetErrorString(err));
        return -1;
    }
    if (count_out) *count_out = count;
    for (int i = 0; i < count; ++i) {
        cudaDeviceProp p{};
        err = cudaGetDeviceProperties(&p, i);
        if (err != cudaSuccess) {
            std::printf("CUDA ERROR cudaGetDeviceProperties(%d): %s\n", i, cudaGetErrorString(err));
            return -1;
        }
        if ((unsigned)p.pciDomainID == bdf.domain && (unsigned)p.pciBusID == bdf.bus &&
            (unsigned)p.pciDeviceID == bdf.device) {
            // NVIDIA endpoints used here are function 0; cudaDeviceProp does not
            // expose PCI function number separately from the device field.
            if (bdf.function != 0) return -1;
            return i;
        }
    }
    return -1;
}

int main(int argc, char** argv) {
    int legacy_hint = argc > 1 ? std::atoi(argv[1]) : 0;
    size_t mib = argc > 2 ? (size_t)std::atoi(argv[2]) : 128;
    long long iters = argc > 3 ? std::atoll(argv[3]) : 10;
    std::string requested_bdf = argc > 4 ? argv[4] : "";
    int hold = argc > 5 ? std::atoi(argv[5]) : 0;
    double min_seconds = argc > 6 ? std::atof(argv[6]) : 0.0;
    double progress_seconds = argc > 7 ? std::atof(argv[7]) : 10.0;
    if (progress_seconds <= 0.0) progress_seconds = 10.0;
    if (iters < 0) iters = 0;
    if (min_seconds < 0.0) min_seconds = 0.0;
    if (iters == 0 && min_seconds == 0.0) {
        std::printf("ERROR: iters and min_seconds_per_direction cannot both be zero\n");
        return 1;
    }
    int dev = legacy_hint;
    std::string bdf;
    if (!requested_bdf.empty()) {
        BdfId want{};
        if (!parse_bdf(requested_bdf, want)) {
            std::printf("ERROR: invalid PCI BDF '%s' (expected DDDD:BB:DD.F)\n", requested_bdf.c_str());
            return 1;
        }
        int cuda_count = 0;
        int resolved = resolve_cuda_ordinal_by_bdf(want, &cuda_count);
        if (resolved < 0) {
            std::printf("ERROR: no CUDA device matches PCI BDF %s (CUDA visible devices: %d)\n",
                        lower_bdf(requested_bdf).c_str(), cuda_count);
            return 1;
        }
        dev = resolved;
        bdf = lower_bdf(requested_bdf);
        if (legacy_hint != dev) {
            std::printf("NOTE: legacy first argument %d ignored as selector; PCI BDF %s resolves to CUDA ordinal %d\n",
                        legacy_hint, bdf.c_str(), dev);
        }
    } else {
        // Legacy ordinal-only invocation: derive the sysfs BDF from CUDA itself.
        cudaDeviceProp p{};
        cudaError_t err = cudaGetDeviceProperties(&p, dev);
        if (err != cudaSuccess) {
            std::printf("CUDA ERROR cudaGetDeviceProperties(%d): %s\n", dev, cudaGetErrorString(err));
            return 2;
        }
        char buf[32];
        std::snprintf(buf, sizeof(buf), "%04x:%02x:%02x.0", p.pciDomainID, p.pciBusID, p.pciDeviceID);
        bdf = buf;
    }
    std::string base = "/sys/bus/pci/devices/" + bdf + "/";
    auto speed = [&]() { return sysread(base + "current_link_speed"); };
    auto width = [&]() { return sysread(base + "current_link_width"); };

    std::printf("target: sysfs BDF=%s -> CUDA ordinal=%d\n", bdf.c_str(), dev);
    std::printf("before cudaSetDevice(%d): link=%s x%s\n", dev, speed().c_str(), width().c_str());
    CK(cudaSetDevice(dev));
    cudaDeviceProp prop{};
    CK(cudaGetDeviceProperties(&prop, dev));
    std::printf("device=%s cc=%d.%d pci=%04x:%02x:%02x.0\n", prop.name, prop.major, prop.minor,
                prop.pciDomainID, prop.pciBusID, prop.pciDeviceID);
    std::printf("after cudaSetDevice/props: link=%s x%s\n", speed().c_str(), width().c_str());
    std::printf("test parameters: buffer=%zu MiB, min_iters=%lld, min_seconds_per_direction=%.1f, progress_every=%.1fs, hold=%ds\n",
                mib, iters, min_seconds, progress_seconds, hold);

    size_t bytes = mib * 1024 * 1024;
    uint32_t* h = nullptr;
    uint32_t* d = nullptr;
    CK(cudaHostAlloc((void**)&h, bytes, cudaHostAllocDefault));
    CK(cudaMalloc((void**)&d, bytes));
    for (size_t i = 0; i < bytes / 4; ++i) h[i] = (uint32_t)i * 2654435761u;
    CK(cudaMemset(d, 0, bytes));
    CK(cudaDeviceSynchronize());
    std::printf("allocated pinned_host=%zu MiB device=%zu MiB\n", mib, mib);

    CK(cudaMemcpy(d, h, bytes, cudaMemcpyHostToDevice));
    CK(cudaDeviceSynchronize());
    std::printf("after warmup H2D copy: link=%s x%s\n", speed().c_str(), width().c_str());
    const std::string expected_width = width();

    auto run_direction = [&](const char* name, bool h2d) -> DirStats {
        DirStats st;
        auto t0 = std::chrono::steady_clock::now();
        auto last_report = t0;
        for (;;) {
            auto now = std::chrono::steady_clock::now();
            double elapsed = std::chrono::duration<double>(now - t0).count();
            bool count_ok = (iters <= 0) || (st.count >= iters);
            bool time_ok = (min_seconds <= 0.0) || (elapsed >= min_seconds);
            if (st.count > 0 && count_ok && time_ok) break;
            if (h2d) {
                CK(cudaMemcpy(d, h, bytes, cudaMemcpyHostToDevice));
            } else {
                CK(cudaMemcpy(h, d, bytes, cudaMemcpyDeviceToHost));
            }
            ++st.count;
            // Sample the real hardware speed frequently. These sysfs reads are tiny
            // compared with a 128/256 MiB transfer and reveal keeper recovery windows.
            std::string s = speed();
            std::string w = width();
            ++st.link_samples;
            bool speed_ok = (s == "5.0 GT/s PCIe");
            bool width_ok = (w == expected_width);
            if (!speed_ok) {
                ++st.off_speed;
                if (st.off_speed <= 10) {
                    std::printf("  [%s iter %lld] LINK NOT GEN2: speed=%s width=x%s\n",
                                name, st.count, s.c_str(), w.c_str());
                    std::fflush(stdout);
                }
            }
            if (!width_ok) ++st.off_width_expected;
            auto now2 = std::chrono::steady_clock::now();
            double elapsed2 = std::chrono::duration<double>(now2 - t0).count();
            if (st.count == 1 || now2 - last_report >= std::chrono::duration_cast<std::chrono::steady_clock::duration>(std::chrono::duration<double>(progress_seconds))) {
                double gb = (double)bytes * st.count / 1e9;
                std::printf("  %s iter=%lld elapsed=%.2fs avg=%.3f GB/s link=%s x%s\n",
                            name, st.count, elapsed2, elapsed2 > 0 ? gb / elapsed2 : 0.0, s.c_str(), w.c_str());
                std::fflush(stdout);
                last_report = now2;
            }
        }
        if (h2d) CK(cudaDeviceSynchronize());
        auto t1 = std::chrono::steady_clock::now();
        st.seconds = std::chrono::duration<double>(t1 - t0).count();
        st.gb_decimal = (double)bytes * st.count / 1e9;
        std::printf("%s: %.3f GiB in %.4f s = %.3f GB/s (decimal), %.3f GiB/s; iterations=%lld link_samples=%lld off_gen2=%lld off_width_expected=%lld (expected x%s)\n",
                    name, st.gb_decimal / 1.073741824, st.seconds, st.gb_decimal / st.seconds,
                    st.gb_decimal / st.seconds / 1.073741824, st.count, st.link_samples, st.off_speed, st.off_width_expected, expected_width.c_str());
        std::fflush(stdout);
        return st;
    };

    DirStats h2d = run_direction("H2D", true);

    // End-to-end H2D data verification: read the device buffer back into host memory
    // (outside the H2D timer) and compare every word with the original pattern.
    CK(cudaMemcpy(h, d, bytes, cudaMemcpyDeviceToHost));
    CK(cudaDeviceSynchronize());
    long long h2d_mismatch = 0;
    for (size_t i = 0; i < bytes / 4; ++i) {
        if (h[i] != (uint32_t)i * 2654435761u) ++h2d_mismatch;
    }
    std::printf("H2D full-buffer verification: %zu words checked, mismatches=%lld %s\n",
                bytes / 4, h2d_mismatch, h2d_mismatch == 0 ? "OK" : "FAIL");

    CK(cudaMemset(d, 0x11, bytes));
    CK(cudaDeviceSynchronize());
    DirStats d2h = run_direction("D2H", false);
    long long d2h_mismatch = 0;
    for (size_t i = 0; i < bytes / 4; ++i) {
        if (h[i] != 0x11111111u) ++d2h_mismatch;
    }
    uint32_t check = h[0];
    std::printf("D2H data check: h[0]=0x%08X expected 0x11111111 %s; full-buffer mismatches=%lld/%zu %s\n",
                check, check == 0x11111111u ? "OK" : "MISMATCH", d2h_mismatch, bytes / 4,
                d2h_mismatch == 0 ? "OK" : "FAIL");

    size_t n = bytes / 4;
    int threads = 256;
    int blocks = (int)((n + threads - 1) / threads);
    touch_kernel<<<blocks, threads>>>(d, n);
    CK(cudaGetLastError());
    CK(cudaDeviceSynchronize());
    CK(cudaMemcpy(h, d, bytes, cudaMemcpyDeviceToHost));
    CK(cudaDeviceSynchronize());
    long long kernel_mismatch = 0;
    const uint32_t expected_kernel = (0x11111111u ^ 0x5A5A5A5Au);
    for (size_t i = 0; i < n; ++i) {
        if (h[i] != expected_kernel) ++kernel_mismatch;
    }
    std::printf("kernel touch executed; h[0]=0x%08X (expected 0x%08X) %s; full-buffer mismatches=%lld/%zu %s\n",
                h[0], expected_kernel, h[0] == expected_kernel ? "OK" : "MISMATCH", kernel_mismatch, n,
                kernel_mismatch == 0 ? "OK" : "FAIL");
    std::printf("after CUDA work: link=%s x%s\n", speed().c_str(), width().c_str());
    for (int i = 0; i < hold; ++i) {
        std::this_thread::sleep_for(std::chrono::seconds(1));
        std::printf("hold %d/%d link=%s x%s\n", i + 1, hold, speed().c_str(), width().c_str());
        std::fflush(stdout);
    }
    CK(cudaFree(d));
    CK(cudaFreeHost(h));
    std::printf("after frees: link=%s x%s\n", speed().c_str(), width().c_str());
    bool data_ok = (h2d_mismatch == 0 && d2h_mismatch == 0 && kernel_mismatch == 0);

    // For long runs the off-speed samples include the brief windows during which
    // nvidia.ko resets the link and the keeper retrains it. A non-zero count is
    // therefore diagnostic, not automatically a data failure; final link state
    // and full-buffer verification + CUDA return codes are the pass criteria.
    std::printf("SUMMARY: target=%s CUDA=%d expected_width=x%s, H2D %.3f GB/s (%lld iters), D2H %.3f GB/s (%lld iters), data=%s, off_gen2_samples=%lld/%lld, off_width_samples=%lld/%lld, final_link=%s x%s\n",
                bdf.c_str(), dev, expected_width.c_str(), h2d.gb_decimal / h2d.seconds, h2d.count, d2h.gb_decimal / d2h.seconds, d2h.count,
                data_ok ? "PASS" : "FAIL", h2d.off_speed + d2h.off_speed,
                h2d.link_samples + d2h.link_samples, h2d.off_width_expected + d2h.off_width_expected,
                h2d.link_samples + d2h.link_samples, speed().c_str(), width().c_str());
    return data_ok ? 0 : 3;
}
