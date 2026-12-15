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

type StringField = { read: () => string; write: (value: string) => void }

async function capFields(input: ToolInput, fields: StringField[]): Promise<void> {
  for (const field of fields) {
    const original = field.read()
    const result = await runCap(input, original)
    if (result.output !== original) field.write(result.output)
    if (result.warning) console.warn(result.warning)
  }
}

async function capOutput(input: ToolInput, output: { output: string }): Promise<void> {
  await capFields(input, [{ read: () => output.output, write: (v) => (output.output = v) }])
}

function eventInput(value: Record<string, unknown>): ToolInput {
  const callID = typeof value.callID === "string" ? value.callID : value.id
  if (typeof value.tool !== "string" || typeof value.sessionID !== "string" || typeof callID !== "string") {
    throw failedClosed()
  }
  return { tool: value.tool, sessionID: value.sessionID, callID }
}

// OpenCode 2.x also runs execute.after for a failed call, with `error` in place of `result`:
// https://github.com/anomalyco/opencode/blob/e454d47935d3c641d99f97e70e3c74d54a9a204c/packages/core/src/tool.ts#L270-L276
// A replaced error drops its metadata and cause, which can hold the raw text.
function errorFields(value: Record<string, unknown>): StringField[] {
  const error = value.error
  if (typeof error !== "object" || error === null || !("message" in error) || typeof error.message !== "string") {
    throw failedClosed()
  }
  const message = error.message
  return [{ read: () => message, write: (v) => (value.error = { message: v }) }]
}

function resultFields(value: Record<string, unknown>): StringField[] {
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
  return fields
}

function eventFields(event: unknown): { input: ToolInput; fields: StringField[] } {
  const value = event as Record<string, unknown>
  if (typeof value !== "object" || value === null) throw failedClosed()
  const input = eventInput(value)
  return { input, fields: value.status === "error" ? errorFields(value) : resultFields(value) }
}

async function capEvent(event: unknown): Promise<void> {
  const { input, fields } = eventFields(event)
  await capFields(input, fields)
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
