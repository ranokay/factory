import assert from "node:assert/strict"
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { test } from "bun:test"
import plugin, { FactoryOutputCapPlugin } from "./output-cap.ts"

type Reply = { output: string; warning?: string }

function withRunner(reply: Reply | "fail", run: (home: string) => Promise<void>): Promise<void> {
  const home = mkdtempSync(join(tmpdir(), "factory-output-cap-"))
  const previousHome = process.env.HOME
  process.env.HOME = home
  const toolsDir = join(home, ".agents", "tools")
  mkdirSync(toolsDir, { recursive: true })
  const capture = join(home, "capture.json")
  const body =
    reply === "fail"
      ? "exit 3"
      : `cat > "${capture}"\nprintf '%s' '${JSON.stringify(reply).replace(/'/g, "'\\''")}'`
  writeFileSync(join(toolsDir, "run"), `#!/bin/sh\nprintf '%s ' "$@" > "${join(home, "argv")}"\n${body}\n`)
  chmodSync(join(toolsDir, "run"), 0o755)
  return run(home).finally(() => {
    process.env.HOME = previousHome
    rmSync(home, { recursive: true, force: true })
  })
}

async function hookFor(): Promise<(input: unknown, output: { title: string; output: string; metadata: unknown }) => Promise<void>> {
  const plugin = (await FactoryOutputCapPlugin()) as unknown as {
    "tool.execute.after": (input: unknown, output: { title: string; output: string; metadata: unknown }) => Promise<void>
  }
  return plugin["tool.execute.after"]
}

type SetupContext = Parameters<typeof plugin.setup>[0]
type AfterHook = Parameters<NonNullable<SetupContext["tool"]>["hook"]>[1]

async function setupHook(): Promise<AfterHook> {
  const hooks: AfterHook[] = []
  const context: SetupContext = {
    tool: {
      hook: (name, callback) => {
        assert.equal(name, "execute.after")
        hooks.push(callback)
        return Promise.resolve(undefined)
      },
    },
  }
  await plugin.setup(context)
  assert.equal(hooks.length, 1)
  return hooks[0]
}

test("the plugin runs the shared output_cap entry point and replaces output.output", async () => {
  await withRunner({ output: "CAPPED" }, async (home) => {
    const hook = await hookFor()
    const output = { title: "t", output: "raw", metadata: null }
    await hook({ tool: "read", sessionID: "s1", callID: "c1" }, output)
    assert.equal(output.output, "CAPPED")
    assert.equal(readFileSync(join(home, "argv"), "utf8"), "output_cap opencode ")
    const sent = JSON.parse(readFileSync(join(home, "capture.json"), "utf8"))
    assert.deepEqual(sent, { sessionID: "s1", callID: "c1", tool: "read", output: "raw" })
  })
})

test("a clean small result leaves the output untouched", async () => {
  await withRunner({ output: "ok\n" }, async () => {
    const hook = await hookFor()
    const output = { title: "t", output: "ok\n", metadata: null }
    await hook({ tool: "bash", sessionID: "s", callID: "c" }, output)
    assert.equal(output.output, "ok\n")
  })
})

test("a runner failure fails closed instead of passing output through", async () => {
  await withRunner("fail", async () => {
    const hook = await hookFor()
    const output = { title: "t", output: "raw", metadata: null }
    await assert.rejects(hook({ tool: "read", sessionID: "s", callID: "c" }, output), /failed closed/)
    assert.equal(output.output, "raw")
  })
})

test("a malformed runner reply fails closed", async () => {
  await withRunner({ output: 42 } as unknown as Reply, async () => {
    const hook = await hookFor()
    const output = { title: "t", output: "raw", metadata: null }
    await assert.rejects(hook({ tool: "read", sessionID: "s", callID: "c" }, output), /failed closed/)
  })
})

test("the OpenCode 2.x setup hook caps each result field once and leaves the event otherwise alone", async () => {
  await withRunner({ output: "CAPPED" }, async (home) => {
    const hook = await setupHook()
    const event = {
      tool: "read",
      sessionID: "s2",
      id: "c2",
      result: {
        output: { type: "text", content: "raw file body" },
        content: [{ type: "text", text: "Read file /x" }],
        metadata: { truncated: false },
      },
    }
    await hook(event)
    assert.equal((event.result.output as { content: string }).content, "CAPPED")
    assert.equal(event.result.content[0].text, "CAPPED")
    assert.deepEqual(event.result.metadata, { truncated: false })
    const invocations = readFileSync(join(home, "capture.json"), "utf8")
    assert.ok(invocations.includes("c2"))
  })
})

test("the OpenCode 2.x setup hook fails closed when the event has no result", async () => {
  await withRunner({ output: "CAPPED" }, async () => {
    const hook = await setupHook()
    await assert.rejects(hook({ tool: "read", sessionID: "s", callID: "c" }), /failed closed/)
  })
})

test("the OpenCode 2.x setup hook passes a failed call's clean error through untouched", async () => {
  await withRunner({ output: "File not found: /x" }, async (home) => {
    const hook = await setupHook()
    const error = { message: "File not found: /x", metadata: { path: "/x" } }
    const event = { tool: "read", sessionID: "s3", id: "c3", status: "error", error }
    await hook(event)
    assert.equal(event.error, error)
    const sent = JSON.parse(readFileSync(join(home, "capture.json"), "utf8"))
    assert.deepEqual(sent, { sessionID: "s3", callID: "c3", tool: "read", output: "File not found: /x" })
  })
})

test("the OpenCode 2.x setup hook replaces a failed call's guarded error and drops its metadata", async () => {
  await withRunner({ output: "Factory output guard: generic-api-key" }, async () => {
    const hook = await setupHook()
    const event = {
      tool: "bash",
      sessionID: "s4",
      id: "c4",
      status: "error",
      error: { message: "raw secret in a failure", metadata: { stderr: "raw secret in a failure" } },
    }
    await hook(event)
    assert.deepEqual(event.error, { message: "Factory output guard: generic-api-key" })
  })
})
