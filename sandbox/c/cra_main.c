/* Builds the reviewed file and the generated tests into one program and runs every test.
 * The same file is compiled as C (cra_main.c) or C++ (copied to cra_main.cpp).
 * A main() in the reviewed file is renamed so it does not clash with this runner.
 */
#define main cra_target_main
#ifdef __cplusplus
#include "target.cpp"
#else
#include "target.c"
#endif
#undef main

#include "cra_test.h"

#ifdef __cplusplus
#include <exception>
#include "tests_gen.cpp"
#else
#include "tests_gen.c"
#endif

#include <fcntl.h>
#include <stdlib.h>

static void cra_on_signal(int sig) {
    const char *what = sig == SIGFPE ? "SIGFPE: arithmetic error (for example division by zero)"
                     : sig == SIGSEGV ? "SIGSEGV: invalid memory access"
                     : sig == SIGBUS ? "SIGBUS: invalid memory access"
                     : sig == SIGALRM ? "Timeout: test ran longer than 3s"
                     : "SIGABRT: program aborted";
    snprintf(cra_msg, sizeof cra_msg, "%s", what);
    siglongjmp(cra_jmp, 2);
}

static void cra_json(FILE *out, const char *s) {
    for (; *s; s++) {
        if (*s == '"' || *s == '\\') fprintf(out, "\\%c", *s);
        else if (*s == '\n') fputs("\\n", out);
        else if ((unsigned char)*s < 0x20) fprintf(out, "\\u%04x", *s);
        else fputc(*s, out);
    }
}

static void cra_run_one(cra_fn fn) {
#ifdef __cplusplus
    try { fn(); }
    catch (const std::exception &e) { snprintf(cra_msg, sizeof cra_msg, "Exception: %s", e.what()); siglongjmp(cra_jmp, 3); }
    catch (...) { snprintf(cra_msg, sizeof cra_msg, "Exception: unknown exception thrown"); siglongjmp(cra_jmp, 3); }
#else
    fn();
#endif
}

int main(void) {
    int saved = dup(1);
    FILE *out = fdopen(saved, "w");
    int devnull = open("/dev/null", O_WRONLY);
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = cra_on_signal;
    sigemptyset(&sa.sa_mask);
    sa.sa_flags = SA_NODEFER;
    int sigs[] = {SIGFPE, SIGSEGV, SIGBUS, SIGALRM, SIGABRT};
    for (int i = 0; i < 5; i++) sigaction(sigs[i], &sa, NULL);

    int any_failed = 0;
    fputs("__CRA_RESULTS__[", out);
    for (int i = 0; i < cra_count; i++) {
        cra_msg[0] = '\0';
        fflush(stdout);
        dup2(devnull, 1);  /* hide the program's own printing */
        int failed = 0;
        if (sigsetjmp(cra_jmp, 1) == 0) {
            alarm(3);
            cra_run_one(cra_tests[i].fn);
            alarm(0);
        } else {
            alarm(0);
            failed = 1;
        }
        fflush(stdout);
        fprintf(out, "%s{\"name\":\"", i ? "," : "");
        cra_json(out, cra_tests[i].name);
        any_failed |= failed;
        fprintf(out, "\",\"ok\":%s,\"error\":\"", failed ? "false" : "true");
        cra_json(out, failed ? cra_msg : "");
        fputs("\"}", out);
    }
    fputs("]\n", out);
    fflush(out);
    return any_failed ? 1 : 0;
}
