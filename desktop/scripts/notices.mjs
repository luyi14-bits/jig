// SPDX-License-Identifier: LicenseRef-MITNC-1.0
// Generate notices for release dependencies only. Run after the Windows build.
import { execFileSync } from "node:child_process";
import { readFileSync, readdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const desktop = fileURLToPath(new URL("..", import.meta.url));
const metadata = JSON.parse(execFileSync("cargo", [
  "metadata", "--locked", "--offline", "--format-version", "1",
  "--filter-platform", "x86_64-pc-windows-gnu",
], { cwd: join(desktop, "src-tauri"), encoding: "utf8", maxBuffer: 32 * 1024 * 1024, windowsHide: true }));
const nodes = new Map(metadata.resolve.nodes.map(n => [n.id, n]));
const reachable = new Set([metadata.resolve.root]);
for (const id of reachable) {
  for (const dep of nodes.get(id).deps) {
    if (dep.dep_kinds.some(kind => kind.kind === null)) reachable.add(dep.pkg);
  }
}
const crates = metadata.packages.filter(pkg => pkg.source && reachable.has(pkg.id));
const sections = [
  "Jig Firewall · third-party license notices",
  "The Jig license applies only to its own code. External components keep their original licenses.",
  "Microsoft WebView2 Loader is covered by the separate WebView2-LICENSE.txt and WebView2-NOTICE.txt files.",
];
const separator = "\n" + "=".repeat(80) + "\n";
function licenses(directory, title, source, expression) {
  const notices = readdirSync(directory, { withFileTypes: true })
    .filter(entry => entry.isFile() && /^(licen[sc]e|copying|copyright|notice|unlicense)([._-]|$)/i.test(entry.name))
    .map(entry => entry.name).sort();
  sections.push(separator, title, source, expression || "See upstream distribution.");
  for (const file of notices) {
    sections.push(file, readFileSync(join(directory,file),"utf8").trim());
  }
  if (!notices.length) sections.push("Source and license details: " + source);
}
for (const crate of crates.sort((a,b) => a.id.localeCompare(b.id))) {
  licenses(dirname(crate.manifest_path), crate.name + " " + crate.version,
    "https://crates.io/crates/" + crate.name + "/" + crate.version, crate.license);
}
for (const name of ["react", "react-dom", "scheduler", "@tauri-apps/api"]) {
  const path = join(desktop, "node_modules", name);
  const pkg = JSON.parse(readFileSync(join(path, "package.json"), "utf8"));
  licenses(path, name + " " + pkg.version, "https://www.npmjs.com/package/" + name + "/v/" + pkg.version, pkg.license);
}
writeFileSync(process.argv[2], sections.join("\n\n") + "\n");
console.log("Notices: " + crates.length + " Rust packages, 4 browser packages.");
