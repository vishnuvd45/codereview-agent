/* Test harness for C and C++ (runs inside the sandbox).
 * Tests are written as:   TEST(name) { CHECK(cond, "message"); CHECK_EQ_INT(4, add(2, 2), "adds"); }
 * Crashes (division by zero, bad memory access) and infinite loops are caught per test.
 */
#ifndef CRA_TEST_H
#define CRA_TEST_H
#include <math.h>
#include <setjmp.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

typedef void (*cra_fn)(void);
static struct { const char *name; cra_fn fn; } cra_tests[256];
static int cra_count = 0;
static sigjmp_buf cra_jmp;
static char cra_msg[512];

static void cra_register(const char *name, cra_fn fn) {
    if (cra_count < 256) { cra_tests[cra_count].name = name; cra_tests[cra_count].fn = fn; cra_count++; }
}

#define TEST(name) \
    static void name(void); \
    __attribute__((constructor)) static void cra_reg_##name(void) { cra_register(#name, name); } \
    static void name(void)

#define CRA_FAIL(...) do { snprintf(cra_msg, sizeof cra_msg, __VA_ARGS__); siglongjmp(cra_jmp, 1); } while (0)

#define CHECK(cond, msg) do { if (!(cond)) CRA_FAIL("AssertionError: %s", (msg)); } while (0)

#define CHECK_EQ_INT(expected, actual, msg) do { \
    long long cra_e = (long long)(expected), cra_a = (long long)(actual); \
    if (cra_e != cra_a) CRA_FAIL("AssertionError: %s (expected %lld, got %lld)", (msg), cra_e, cra_a); } while (0)

#define CHECK_EQ_DBL(expected, actual, msg) do { \
    double cra_e = (double)(expected), cra_a = (double)(actual); \
    if (fabs(cra_e - cra_a) > 1e-6 * (fabs(cra_e) > 1.0 ? fabs(cra_e) : 1.0)) \
        CRA_FAIL("AssertionError: %s (expected %g, got %g)", (msg), cra_e, cra_a); } while (0)

#define CHECK_EQ_STR(expected, actual, msg) do { \
    const char *cra_e = (expected), *cra_a = (actual); \
    if (!cra_e || !cra_a || strcmp(cra_e, cra_a) != 0) \
        CRA_FAIL("AssertionError: %s (expected \"%s\", got \"%s\")", (msg), cra_e ? cra_e : "NULL", cra_a ? cra_a : "NULL"); } while (0)

#endif
