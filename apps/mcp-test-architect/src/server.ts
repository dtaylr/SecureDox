#!/usr/bin/env node
import { createInterface } from "node:readline";
import { callTool, tools } from "./tools.ts";

type JsonRpcRequest = {
  jsonrpc?: "2.0";
  id?: string | number | null;
  method?: string;
  params?: Record<string, unknown>;
};

function toolListPayload() {
  return {
    tools: tools.map((tool) => ({
      name: tool.name,
      description: tool.description,
      inputSchema: tool.inputSchema
    }))
  };
}

function respond(id: JsonRpcRequest["id"], result: unknown): void {
  writeMessage({ jsonrpc: "2.0", id: id ?? null, result });
}

function respondError(id: JsonRpcRequest["id"], code: number, message: string): void {
  writeMessage({ jsonrpc: "2.0", id: id ?? null, error: { code, message } });
}

function writeMessage(payload: unknown): void {
  // The MCP stdio transport is one JSON message per line.
  process.stdout.write(`${JSON.stringify(payload)}\n`);
}

function toTextContent(value: unknown) {
  return [
    {
      type: "text",
      text: JSON.stringify(value, null, 2)
    }
  ];
}

function handle(request: JsonRpcRequest): void {
  // A message without an id is a notification: it is never answered.
  if (request.id === undefined) {
    return;
  }
  try {
    switch (request.method) {
      case "initialize":
        respond(request.id, {
          protocolVersion: "2024-11-05",
          capabilities: {
            tools: {}
          },
          serverInfo: {
            name: "securedox-mcp-test-architect",
            version: "0.1.0"
          }
        });
        return;
      case "tools/list":
        respond(request.id, toolListPayload());
        return;
      case "tools/call": {
        const params = request.params ?? {};
        const name = typeof params.name === "string" ? params.name : "";
        const args =
          params.arguments && typeof params.arguments === "object"
            ? (params.arguments as Record<string, unknown>)
            : {};
        if (!tools.some((tool) => tool.name === name)) {
          respondError(request.id, -32602, `Unknown tool: ${name || "<missing>"}`);
          return;
        }
        try {
          respond(request.id, { content: toTextContent(callTool(name, args)), isError: false });
        } catch (error) {
          // Part of the result, so that the model sees what went wrong.
          const message = error instanceof Error ? error.message : String(error);
          respond(request.id, { content: [{ type: "text", text: message }], isError: true });
        }
        return;
      }
      case "ping":
        respond(request.id, {});
        return;
      default:
        respondError(request.id, -32601, `Unsupported MCP method: ${request.method ?? "<missing>"}`);
    }
  } catch (error) {
    respondError(request.id, -32000, error instanceof Error ? error.message : String(error));
  }
}

if (process.argv.includes("--list-tools")) {
  console.log(JSON.stringify(toolListPayload(), null, 2));
  process.exit(0);
}

createInterface({ input: process.stdin }).on("line", (line) => {
  if (!line.trim()) {
    return;
  }
  let message: unknown;
  try {
    message = JSON.parse(line);
  } catch {
    respondError(null, -32700, "Parse error");
    return;
  }
  if (typeof message !== "object" || message === null || Array.isArray(message)) {
    respondError(null, -32600, "Invalid request");
    return;
  }
  handle(message);
});
