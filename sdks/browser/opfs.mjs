// SPDX-License-Identifier: Apache-2.0
// Experimental immutable page store for cooperating same-origin clients.
const stride = 256
const maxColumns = 1500
const maxData = stride * maxColumns * 8
const maxValue = maxData + 1024
const prefix = 64
const digest = 32
const header = 16
const magic = 0x31504243 // CBP1 in little-endian order

function checkId(id) {
  if (typeof id !== "string" || !/^[a-z0-9][a-z0-9_-]{0,62}$/.test(id)) {
    throw new TypeError("Invalid page ID")
  }
}

function same(a, b) {
  return a.length === b.length && a.every((byte, i) => byte === b[i])
}

function bounded() {
  let active = false
  return async operation => {
    if (active) throw new DOMException("Page operation in progress", "InvalidStateError")
    active = true
    try {
      return await operation()
    } finally {
      active = false
    }
  }
}

async function hash(bytes) {
  return new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))
}

async function read(handle, name) {
  const file = await handle.getFile()
  if (file.size <= prefix + digest || file.size > prefix + maxValue + digest) {
    throw new RangeError("Invalid OPFS record length")
  }
  const bytes = new Uint8Array(await file.arrayBuffer())
  if (bytes.length !== file.size || !same(bytes.subarray(0, prefix), name)
      || !same(bytes.subarray(-digest), await hash(bytes.subarray(0, -digest)))) {
    throw new Error("OPFS record integrity check failed")
  }
  return bytes.subarray(prefix, -digest)
}

export async function openOpfsStore(host = globalThis.navigator) {
  if (!host?.storage?.getDirectory || !host.locks?.request || !globalThis.crypto?.subtle) {
    throw new Error("OPFS, Web Locks and Web Crypto are required")
  }
  const root = await host.storage.getDirectory()
  const directory = await root.getDirectoryHandle("crankbase-pages-1", {create: true})
  const run = bounded()

  function access(id, value) {
    return run(async () => {
      checkId(id)
      const name = new Uint8Array(prefix)
      name.set(new TextEncoder().encode(id))
      const file = "p-" + id
      // Snapshot the input before waiting for a peer to release the lock.
      let record
      if (value !== undefined) {
        if (!(value instanceof Uint8Array) || !value.length || value.length > maxValue) {
          throw new RangeError("Invalid page value")
        }
        record = new Uint8Array(prefix + value.length + digest)
        record.set(name)
        record.set(value, prefix)
        record.set(await hash(record.subarray(0, -digest)), record.length - digest)
      }
      return host.locks.request("crankbase-pages-1/" + file, async () => {
        let handle
        try {
          handle = await directory.getFileHandle(file)
        } catch (error) {
          if (!record || error.name !== "NotFoundError") throw error
        }
        if (handle) {
          const prior = await read(handle, name)
          if (!record) return prior
          if (!same(prior, record.subarray(prefix, -digest))) {
            throw new DOMException("Page ID already in use", "ConstraintError")
          }
          return
        }
        handle = await directory.getFileHandle(file, {create: true})
        const stream = await handle.createWritable()
        try {
          await stream.write(record)
          await stream.close()
        } catch (error) {
          await stream.abort().catch(() => {})
          throw error
        }
        if (!same(await read(handle, name), record.subarray(prefix, -digest))) {
          throw new Error("OPFS readback mismatch")
        }
      })
    })
  }
  return Object.freeze({
    async put(id, bytes) {
      if (bytes === undefined) throw new TypeError("Missing page value")
      return access(id, bytes)
    },
    get: id => access(id),
  })
}

function checkLayout(rows, columns) {
  if (!Number.isInteger(rows) || rows < 1 || rows > stride ||
      !Number.isInteger(columns) || columns < 1 || columns > maxColumns) {
    throw new RangeError("Invalid PAX dimensions")
  }
}

// Each instance owns its Wasm memory. Only the newly grown pages are host storage.
export function createPageScanner(module, store) {
  if (WebAssembly.Module.imports(module).length) throw new Error("Expected freestanding Wasm")
  const {memory, cb_scan, cb_project, crank_alloc} = new WebAssembly.Instance(module).exports
  if (!(memory instanceof WebAssembly.Memory) || crank_alloc ||
      cb_scan?.length !== 5 || cb_project?.length !== 6) {
    throw new Error("Expected CrankBase freestanding scan exports")
  }
  const start = memory.grow(Math.ceil((maxData + 40) / 65536)) * 65536
  const out = start + maxData
  const run = bounded()

  function save(id, rows, cells) {
    return run(async () => {
      checkId(id)
      if (!(cells instanceof BigUint64Array)) throw new TypeError("Expected BigUint64Array")
      const columns = cells.length / stride
      checkLayout(rows, columns)
      const page = new Uint8Array(header + cells.byteLength)
      const view = new DataView(page.buffer)
      view.setUint32(0, magic, true)
      view.setUint32(4, rows, true)
      view.setUint32(8, columns, true)
      view.setUint32(12, stride, true)
      // Never persist stale values from inactive lanes on a short page.
      for (let c = 0; c < columns; c++) {
        for (let i = c * stride; i < c * stride + rows; i++) {
          view.setBigUint64(header + i * 8, cells[i], true)
        }
      }
      await store.put(id, page)
    })
  }

  function query(id, column) {
    return run(async () => {
      checkId(id)
      const page = await store.get(id)
      if (!(page instanceof Uint8Array) || page.length < header) throw new Error("Short PAX page")
      const view = new DataView(page.buffer, page.byteOffset, page.byteLength)
      const rows = view.getUint32(4, true)
      const columns = view.getUint32(8, true)
      checkLayout(rows, columns)
      const count = columns * stride
      if (view.getUint32(0, true) !== magic || view.getUint32(12, true) !== stride ||
          page.length !== header + count * 8) throw new Error("Unsupported PAX page")
      if (column !== undefined && (!Number.isInteger(column) || column < 0 || column >= columns)) {
        throw new RangeError("Invalid projection")
      }
      const data = new Uint8Array(memory.buffer, start, count * 8)
      const result = new DataView(memory.buffer, out, 40)
      try {
        data.set(page.subarray(header))
        const code = column === undefined
          ? cb_scan(start, count, BigInt(rows), out, 5)
          : cb_project(start, count, BigInt(rows), BigInt(column), out, 5)
        if (code !== 0) throw new Error("PAX scan failed with code " + code)
        return {
          rows: result.getBigUint64(0, true),
          columns: result.getBigUint64(8, true),
          selected: result.getBigUint64(16, true),
          total: result.getBigUint64(24, true),
          weighted: result.getBigUint64(32, true),
        }
      } finally {
        data.fill(0)
        new Uint8Array(memory.buffer, out, 40).fill(0)
      }
    })
  }

  return Object.freeze({
    save,
    scan: id => query(id),
    async project(id, column) {
      if (column === undefined) throw new TypeError("Missing projection")
      return query(id, column)
    },
  })
}
