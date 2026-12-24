/** The tests inside VS Code: a list of named functions, so that no test framework is needed. */
import { tests } from "./extension";

export async function run(): Promise<void> {
  const failed: string[] = [];
  for (const [name, work] of tests) {
    try { await work(); console.log(`  ok   ${name}`); } catch (e) { failed.push(name); console.error(`  FAIL ${name}\n${e instanceof Error ? e.stack : String(e)}`); }
  }
  console.log(`${tests.length - failed.length} of ${tests.length} passed`);
  if (failed.length) { throw new Error(`failed: ${failed.join(", ")}`); }
}
