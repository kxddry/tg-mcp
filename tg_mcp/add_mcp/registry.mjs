// add-mcp owns client discovery, location, transport fields and each server schema.
// Render in memory so the installer can check ownership before replacing a file.
import { readFileSync } from "node:fs";
import { isDeepStrictEqual } from "node:util";
import { agents, detectGlobalAgents, getAgentTypes } from "add-mcp";
import { parseTree, getNodeValue, modify, applyEdits } from "jsonc-parser";
import { parseDocument } from "yaml";

async function catalog(server) {
  const detected = new Set(await detectGlobalAgents());
  const options = { local: false, cwd: process.cwd() };
  return getAgentTypes().map(id => {
    const agent = agents[id];
    const path = agent.resolveConfigPath?.(agent, options) ?? agent.configPath;
    const entry = agent.transformConfig("telegram", server, { local: false, configKey: agent.configKey });
    return {
      id, title: agent.displayName, path, entry, format: agent.format, detected: detected.has(id),
      keys: agent.configKey.split(/(?<!\\)\./).map(k => k.replaceAll("\\.", ".")).concat("telegram"),
    };
  });
}

function unique(node) {
  if (node.type === "object") {
    const names = node.children.map(p => p.children[0].value);
    if (new Set(names).size !== names.length) throw Error();
  }
  node.children?.forEach(unique);
}

function jsonDocument(source) {
  const errors = [];
  const root = parseTree(source, errors, { allowTrailingComma: true });
  if (errors.length || root?.type !== "object") throw Error();
  unique(root);
  return JSON.parse(JSON.stringify(getNodeValue(root)));
}

function edit({ source, format, keys, entry, remove }) {
  const json = format === "json";
  const yaml = text => {
    const doc = parseDocument(text, { version: format === "yaml-1.1" ? "1.1" : "1.2" });
    if (doc.errors.length || doc.warnings.length) throw Error();
    return doc;
  };
  const doc = json ? null : yaml(source);
  const old = json ? jsonDocument(source || "{}") : doc.toJS() ?? {};
  let table = old;
  for (const key of keys.slice(0, -1)) {
    if (!Object.hasOwn(table, key)) {
      if (remove) return { status: "absent" };
      table[key] = {};
    }
    table = table[key];
    if (!table || typeof table !== "object" || Array.isArray(table)) throw Error();
  }
  const name = keys.at(-1);
  if (Object.hasOwn(table, name)) {
    if (!isDeepStrictEqual(table[name], entry)) return { status: "conflict" };
    if (!remove) return { status: "present" };
    delete table[name];
  } else {
    if (remove) return { status: "absent" };
    table[name] = entry;
  }

  let result;
  if (json) {
    const formattingOptions = { insertSpaces: true, tabSize: 2, eol: source.includes("\r\n") ? "\r\n" : "\n" };
    result = applyEdits(source, modify(source, keys, remove ? undefined : entry, { formattingOptions }));
  } else {
    if (remove) doc.deleteIn(keys);
    else {
      if (!doc.contents) doc.contents = doc.createNode({});
      const parent = keys.slice(0, -1);
      if (!doc.hasIn(parent)) doc.setIn(parent, doc.createNode({}));
      doc.setIn(keys, entry);
    }
    result = doc.toString();
  }
  const updated = json ? jsonDocument(result) : yaml(result).toJS();
  if (!isDeepStrictEqual(old, updated)) throw Error();
  return { status: remove ? "removed" : "added", result };
}

try {
  const request = JSON.parse(readFileSync(0, "utf8"));
  const response = request.server ? await catalog(request.server) : edit(request);
  process.stdout.write(JSON.stringify(response));
} catch {
  // Parsing errors may include unrelated credentials.
  process.exitCode = 1;
}
