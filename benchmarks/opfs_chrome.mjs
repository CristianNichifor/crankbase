// SPDX-License-Identifier: Apache-2.0
// Isolated Chrome run with no external browser harness or dependency downloads.
import {spawn} from "node:child_process"
import {randomUUID} from "node:crypto"
import {once} from "node:events"
import {mkdtemp, readFile, rm} from "node:fs/promises"
import {createServer} from "node:http"
import {tmpdir} from "node:os"
import {join} from "node:path"

const pages = new Map([
  ["/opfs.html", ["text/html; charset=utf-8", await readFile("benchmarks/opfs.html")]],
  ["/opfs.mjs", ["text/javascript", await readFile("sdks/browser/opfs.mjs")]],
  ["/sealed.mjs", ["text/javascript", await readFile("sdks/browser/sealed.mjs")]],
  ["/module.wasm", ["application/wasm", await readFile(process.argv[2])]],
])
const token = randomUUID()
const result = Promise.withResolvers()
let loaded = false
let reopened = false
const server = createServer((request, response) => {
  const url = request.url
  if (request.method === "POST" && url === "/" + token + "/pass" && reopened) {
    response.writeHead(204).end()
    result.resolve()
    return
  }
  if (request.method === "POST" && url === "/" + token + "/fail") {
    response.writeHead(204).end()
    result.reject(new Error("Chrome OPFS check failed"))
    return
  }
  if (url === "/opfs.html") loaded = true
  if (url === "/opfs.html?reopen" && loaded) reopened = true
  const page = pages.get(url === "/opfs.html?reopen" ? "/opfs.html" : url)
  if (request.method !== "GET" || !page) {
    response.writeHead(404).end()
    return
  }
  response.writeHead(200, {"Content-Type": page[0], "Cache-Control": "no-store"}).end(page[1])
})

const profile = await mkdtemp(join(tmpdir(), "crankbase-chrome-"))
let browser
let deadline
try {
  server.listen(0, "127.0.0.1")
  await once(server, "listening")
  const url = "http://127.0.0.1:" + server.address().port + "/opfs.html#" + token
  browser = spawn("google-chrome", [
    "--headless", "--no-first-run", "--disable-background-networking", "--disable-sync",
    "--disable-gpu", "--enable-logging=stderr", "--user-data-dir=" + profile, url,
  ], {stdio: ["ignore", "ignore", "inherit"]})
  browser.once("error", result.reject)
  browser.once("exit", (code, signal) =>
    result.reject(new Error("Chrome exited before proof " + (signal || code))))
  deadline = setTimeout(() => result.reject(new Error("Missing browser proof after 30s")), 30000)
  await result.promise
  console.log("Chrome passed Direct Wasm OPFS reload and sealed projection")
} finally {
  clearTimeout(deadline)
  server.close()
  server.closeAllConnections()
  if (browser?.pid && browser.exitCode === null && browser.signalCode === null) {
    const force = setTimeout(() => browser.kill("SIGKILL"), 3000)
    browser.kill()
    await once(browser, "exit")
    clearTimeout(force)
  }
  await rm(profile, {recursive: true, force: true, maxRetries: 3})
}
