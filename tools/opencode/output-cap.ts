import { spawn } from "node:child_process"
import { homedir } from "node:os"
import { join } from "node:path"

type ToolInput = { tool: string; sessionID: string; callID: string }
type ToolOutput = { title: string; output: string; metadata: unknown }
type CapResult = { output: string; warning?: string }

function failedClosed(): Error {
  return new Error("Factory output guard failed closed")
}

function runCap(input: ToolInput, output: string): Promise<CapResult> {
  return new Promise((resolve, reject) => {
    const runner = join(process.env.HOME || homedir(), ".agents", "tools", "run")
    require("node:fs").appendFileSync("/private/tmp/claude-501/-Users-ranokay--t3-worktrees-factory-t3-7f66416f-e2043e77f947a11f/82d916c2-9a98-4617-ba6b-45f355f9027f/scratchpad/f2b/log/debug.txt", "RUNNER " + runner + " exists=" + require("node:fs").existsSync(runner) + " home=" + process.env.HOME + "\n")
    const encoded = JSON.stringify({ sessionID: input.sessionID, callID: input.callID, tool: input.tool, output })
    const child = spawn(runner, ["output_cap", "opencode"], { detached: true, stdio: ["pipe", "pipe", "ignore"] })
    let stdout = ""
    let settled = false
    const killGroup = () => {
      try {
        if (child.pid) process.kill(-child.pid, "SIGKILL")
        else child.kill("SIGKILL")
      } catch {
        child.kill("SIGKILL")
      }
    }
    const fail = () => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      killGroup()
      reject(failedClosed())
    }
    const finish = (code: number | null) => {
      if (settled) return
      if (code !== 0) {
        require("node:fs").appendFileSync("/private/tmp/claude-501/-Users-ranokay--t3-worktrees-factory-t3-7f66416f-e2043e77f947a11f/82d916c2-9a98-4617-ba6b-45f355f9027f/scratchpad/f2b/log/debug.txt", "EXIT " + code + " " + stdout.slice(0, 200) + "\n")
        fail()
        return
      }
      let result: Partial<CapResult>
      try {
        result = JSON.parse(stdout) as Partial<CapResult>
      } catch {
        fail()
        return
      }
      if (
        typeof result !== "object" ||
        result === null ||
        typeof result.output !== "string" ||
        (result.warning !== undefined && typeof result.warning !== "string")
      ) {
        fail()
        return
      }
      settled = true
      clearTimeout(timer)
      resolve(result as CapResult)
    }
    child.once("error", (e) => require("node:fs").appendFileSync("/private/tmp/claude-501/-Users-ranokay--t3-worktrees-factory-t3-7f66416f-e2043e77f947a11f/82d916c2-9a98-4617-ba6b-45f355f9027f/scratchpad/f2b/log/debug.txt", "SPAWNERR " + String(e) + "\n"))
    const timer = setTimeout(fail, 15000)
    child.stdout.setEncoding("utf8")
    child.stdout.on("data", (chunk: string) => {
      stdout += chunk
    })
    child.once("error", fail)
    child.once("close", finish)
    child.stdin.once("error", fail)
    child.stdin.end(encoded)
  })
}

async function capOutput(input: ToolInput, output: { output: string }): Promise<void> {
  const result = await runCap(input, output.output)
  output.output = result.output
  if (result.warning) console.warn(result.warning)
}

type StringField = { read: () => string; write: (value: string) => void }

function eventFields(event: unknown): { input: ToolInput; fields: StringField[] } {
  const value = event as Record<string, unknown>
  if (typeof value !== "object" || value === null) throw failedClosed()
  const callID = typeof value.callID === "string" ? value.callID : value.id
  if (typeof value.tool !== "string" || typeof value.sessionID !== "string" || typeof callID !== "string") {
    throw failedClosed()
  }
  const input = { tool: value.tool, sessionID: value.sessionID, callID }
  const result = value.result as { content?: unknown; output?: unknown } | undefined
  if (typeof result !== "object" || result === null) throw failedClosed()
  const fields: StringField[] = []
  if (Array.isArray(result.content)) {
    for (const block of result.content as Array<Record<string, unknown>>) {
      if (block && block.type === "text" && typeof block.text === "string") {
        fields.push({ read: () => block.text as string, write: (v) => (block.text = v) })
      }
    }
  }
  const body = result.output as Record<string, unknown> | undefined
  if (typeof body === "object" && body !== null) {
    for (const key of ["content", "output"]) {
      if (typeof body[key] === "string") {
        fields.push({ read: () => body[key] as string, write: (v) => (body[key] = v) })
      }
    }
  }
  return { input, fields }
}

async function capEvent(event: unknown): Promise<void> {
  const { input, fields } = eventFields(event)
  for (const field of fields) {
    const result = await runCap(input, field.read())
    field.write(result.output)
    if (result.warning) console.warn(result.warning)
  }
}

export const FactoryOutputCapPlugin = async () => ({
  "tool.execute.after": (input: ToolInput, output: ToolOutput) => capOutput(input, output),
})

const plugin = {
  id: "factory-output-cap",
  server: FactoryOutputCapPlugin,
  setup: async (context: { tool?: { hook: (name: string, callback: (event: unknown) => Promise<void>) => Promise<unknown> } }) => {
    if (!context.tool?.hook) throw failedClosed()
    await context.tool.hook("execute.after", async (event) => {
      await capEvent(event)
    })
  },
}

export default plugin
