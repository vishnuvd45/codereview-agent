// Test harness for Java (runs inside the sandbox).
// Calls every public static void test*() method of GeneratedTests and prints the results as JSON.
import java.io.OutputStream;
import java.io.PrintStream;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.lang.reflect.Modifier;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Comparator;
import java.util.List;
import java.util.Objects;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;

public class CraRunner {
    static final String MARKER = "__CRA_RESULTS__";

    static String esc(String s) {
        StringBuilder b = new StringBuilder();
        for (char c : String.valueOf(s).toCharArray()) {
            switch (c) {
                case '"': b.append("\\\""); break;
                case '\\': b.append("\\\\"); break;
                case '\n': b.append("\\n"); break;
                case '\r': b.append("\\r"); break;
                case '\t': b.append("\\t"); break;
                default: if (c < 0x20) b.append(String.format("\\u%04x", (int) c)); else b.append(c);
            }
        }
        return b.toString();
    }

    static String describe(Throwable t, String targetFile) {
        String name = t instanceof AssertionError ? "AssertionError" : t.getClass().getSimpleName();
        String msg = name + ": " + t.getMessage();
        for (StackTraceElement e : t.getStackTrace()) {
            if (targetFile.equals(e.getFileName())) { msg += " (" + targetFile + " line " + e.getLineNumber() + ")"; break; }
        }
        return msg.length() > 400 ? msg.substring(0, 400) : msg;
    }

    public static void main(String[] args) throws Exception {
        String targetFile = args.length > 0 ? args[0] : "";
        PrintStream real = System.out;
        PrintStream sink = new PrintStream(OutputStream.nullOutputStream());
        List<String> rows = new ArrayList<>();
        Class<?> c = Class.forName("GeneratedTests");
        Method[] methods = c.getDeclaredMethods();
        Arrays.sort(methods, Comparator.comparing(Method::getName));
        ExecutorService pool = Executors.newCachedThreadPool(r -> { Thread t = new Thread(r); t.setDaemon(true); return t; });
        for (Method m : methods) {
            if (!m.getName().startsWith("test") || !Modifier.isStatic(m.getModifiers()) || m.getParameterCount() != 0) continue;
            m.setAccessible(true);
            String error = "";
            System.setOut(sink);
            System.setErr(sink);
            try {
                Future<?> f = pool.submit(() -> { m.invoke(null); return null; });
                f.get(3, TimeUnit.SECONDS);
            } catch (TimeoutException e) {
                error = "Timeout: test ran longer than 3s";
            } catch (java.util.concurrent.ExecutionException e) {
                Throwable t = e.getCause();
                if (t instanceof InvocationTargetException) t = t.getCause();
                error = describe(t, targetFile);
            } finally {
                System.setOut(real);
            }
            rows.add("{\"name\":\"" + esc(m.getName()) + "\",\"ok\":" + error.isEmpty() + ",\"error\":\"" + esc(error) + "\"}");
        }
        real.println(MARKER + "[" + String.join(",", rows) + "]");
        System.exit(rows.stream().anyMatch(r -> r.contains("\"ok\":false")) ? 1 : 0);
    }
}

/** Assertions for generated tests. */
class Check {
    static void isTrue(boolean cond, String msg) {
        if (!cond) throw new AssertionError(msg);
    }

    static void eq(Object expected, Object actual, String msg) {
        if (expected instanceof Number && actual instanceof Number) {
            eq(((Number) expected).doubleValue(), ((Number) actual).doubleValue(), msg);
            return;
        }
        if (!Objects.equals(expected, actual))
            throw new AssertionError(msg + " (expected " + expected + ", got " + actual + ")");
    }

    static void eq(double expected, double actual, String msg) {
        if (Math.abs(expected - actual) > 1e-6 * Math.max(1.0, Math.abs(expected)))
            throw new AssertionError(msg + " (expected " + expected + ", got " + actual + ")");
    }

    static Throwable throwsAny(Runnable r, String msg) {
        try { r.run(); } catch (Throwable t) { return t; }
        throw new AssertionError(msg);
    }
}
