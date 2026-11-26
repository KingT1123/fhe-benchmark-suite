// seckey_encrypt_demo.cpp -- minimal reproducible example (HElib v2.3.0,
// commit 3e337a6) of two observations of the HElib latency pilot.
//
// A. SecKey overrides Encrypt. helib::SecKey derives from helib::PubKey and
//    re-declares the Encrypt methods with `override` (include/helib/keys.h,
//    lines 398-411: "These methods override the public-key Encrypt methods");
//    SecKey::Encrypt (src/keys.cpp, from line 1553) performs secret-key
//    encryption (SecKey::skEncrypt, line 1424). Because Encrypt is virtual,
//    calling it through a `const PubKey&` bound to a SecKey -- the pattern of
//    HElib's own examples, `const helib::PubKey& public_key = secret_key;` --
//    still encrypts with the SECRET key. A real public-key encryption needs a
//    separate PubKey object (`helib::PubKey pk(sk);`). Secret-key encryption
//    adds less noise, so it overstates the depth a configuration supports.
//    Shown here for BGV with bits=119, c=2 (two ciphertext primes, p=1032193):
//    the capacity of a fresh ciphertext and the number of successive
//    multiplication+relinearization rounds that decrypt correctly, with each
//    encryption path.
// B. Noise margin after a rotation (the "KS-noise-ratio" warnings, src/
//    Ctxt.cpp lines 833-838: the key switch adds more noise than the
//    ciphertext held). For the pilot's configurations (CKKS bits=119 c=2;
//    BGV bits=120 c=3), public-key encryption: capacity of a fresh ciphertext,
//    after one rotation, and after a further multiplication+relinearization,
//    each checked by decryption.
// Build/run in helib-env (no arguments):
//   g++ -std=c++17 -O2 seckey_encrypt_demo.cpp -o demo -lhelib -lntl -lgmp -pthread && ./demo
#include <helib/helib.h>
#include <cmath>
#include <iostream>
#include <random>

using namespace helib;

static std::mt19937_64 rng(12345);

// encrypt fresh random slots (BGV {0,1}, CKKS [-1,1]) with the given key object
static Ctxt fresh(const Context &ctx, const PubKey &key, std::vector<double> &x) {
    const long n = ctx.getEA().size();
    x.resize(n);
    Ctxt c(key);
    if (ctx.isCKKS()) {
        std::uniform_real_distribution<double> u(-1, 1);
        for (auto &v : x) v = u(rng);
        key.Encrypt(c, Ptxt<CKKS>(ctx, x));
    } else {
        std::vector<long> w(n);
        for (long i = 0; i < n; i++) { w[i] = long(rng() % 2); x[i] = double(w[i]); }
        key.Encrypt(c, Ptxt<BGV>(ctx, w));
    }
    return c;
}
// true if c decrypts to x (BGV exactly mod p; CKKS within 1e-2, the pilot's threshold)
static bool correct(const Context &ctx, const SecKey &sk, const Ctxt &c, const std::vector<double> &x) {
    try {
        if (ctx.isCKKS()) {
            Ptxt<CKKS> p(ctx); sk.Decrypt(p, c);
            for (size_t i = 0; i < x.size(); i++)
                if (std::abs(p[i].real() - x[i]) / std::max(1.0, std::abs(x[i])) >= 1e-2) return false;
        } else {
            Ptxt<BGV> p(ctx); sk.Decrypt(p, c);
            const long t = ctx.getP();
            for (size_t i = 0; i < x.size(); i++)
                if (((NTL::conv<long>(NTL::ConstTerm(p[i].getData())) % t) + t) % t != std::lround(x[i]) % t) return false;
        }
        return true;
    } catch (const std::exception &) { return false; }  // HElib refuses: too much noise
}

int main() {
    // ---- A: the two encryption paths
    {
        Context ctx = ContextBuilder<BGV>().m(16384).p(1032193).r(1).bits(119).c(2).build();
        SecKey sk(ctx);
        sk.GenSecKey(0, 2);
        const PubKey &ref = sk;   // reference to the SecKey: Encrypt is SecKey::Encrypt (secret key)
        const PubKey pk(sk);      // separate PubKey object: Encrypt is PubKey::Encrypt (public key)
        for (int path = 0; path < 2; path++) {
            const PubKey &key = path == 0 ? ref : pk;
            std::vector<double> x, y;
            Ctxt acc = fresh(ctx, key, x);
            std::cout << "A " << (path == 0 ? "PubKey& bound to SecKey (secret-key encryption)"
                                            : "separate PubKey object (public-key encryption) ")
                      << ": fresh capacity " << std::lround(acc.capacity()) << " bits";
            int depth = 0;
            for (int d = 1; d <= 3; d++) {
                Ctxt b = fresh(ctx, key, y);
                acc.multLowLvl(b);
                acc.reLinearize();
                for (size_t i = 0; i < x.size(); i++) x[i] *= y[i];
                if (!correct(ctx, sk, acc, x)) break;
                depth = d;
            }
            std::cout << ", correct multiplication rounds: " << depth << "\n";
        }
    }
    // ---- B: noise margin after one rotation, pilot configurations
    for (int scheme = 0; scheme < 2; scheme++) {
        const bool ckks = scheme == 0;
        Context ctx = ckks ? ContextBuilder<CKKS>().m(16384).bits(119).precision(20).c(2).build()
                           : ContextBuilder<BGV>().m(16384).p(1032193).r(1).bits(120).c(3).build();
        SecKey sk(ctx);
        sk.GenSecKey(0, 2);
        sk.GenKeySWmatrix(1, ctx.getZMStar().genToPow(0, 1), 0, 0);
        sk.setKeySwitchMap();
        const PubKey pk(sk);
        std::vector<double> x, y;
        Ctxt c = fresh(ctx, pk, x);
        const long cap0 = std::lround(c.capacity());
        ctx.getEA().rotate1D(c, 0, 1);
        std::vector<double> xr(x.size());
        for (size_t i = 0; i < x.size(); i++) xr[ctx.getZMStar().addCoord(0, i, 1)] = x[i];
        const long cap1 = std::lround(c.capacity());
        const bool ok1 = correct(ctx, sk, c, xr);
        Ctxt b = fresh(ctx, pk, y);
        c.multLowLvl(b);
        c.reLinearize();
        for (size_t i = 0; i < xr.size(); i++) xr[i] *= y[i];
        const long cap2 = std::lround(c.capacity());
        const bool ok2 = correct(ctx, sk, c, xr);
        std::cout << "B " << (ckks ? "CKKS bits=119 c=2" : "BGV bits=120 c=3") << ": capacity fresh " << cap0
                  << ", after rotation " << cap1 << (ok1 ? " (correct)" : " (WRONG)")
                  << ", after a further multiplication+relinearization " << cap2 << (ok2 ? " (correct)" : " (WRONG)")
                  << "\n";
    }
    return 0;
}
