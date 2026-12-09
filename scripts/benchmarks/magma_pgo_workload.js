'use strict';

// Wasm module with linear memory (1..4 pages), funcref table (2 entries for
// call_indirect), JS import env.tick(i32)->i32, and exports:
//   - step(x): calls env.tick(x * 3)
//   - mem_kernel(offset, count, mode): loads/transforms/stores i32 via call_indirect
//   - memory: exported linear memory
const wasmBytes = new Uint8Array([
  0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00,
  0x01, 0x0d, 0x02, 0x60, 0x01, 0x7f, 0x01, 0x7f, 0x60, 0x03, 0x7f, 0x7f, 0x7f, 0x01, 0x7f,
  0x02, 0x0c, 0x01, 0x03, 0x65, 0x6e, 0x76, 0x04, 0x74, 0x69, 0x63, 0x6b, 0x00, 0x00,
  0x03, 0x05, 0x04, 0x00, 0x00, 0x00, 0x01,
  0x04, 0x05, 0x01, 0x70, 0x01, 0x02, 0x02,
  0x05, 0x04, 0x01, 0x01, 0x01, 0x04,
  0x07, 0x1e, 0x03,
    0x04, 0x73, 0x74, 0x65, 0x70, 0x00, 0x01,
    0x0a, 0x6d, 0x65, 0x6d, 0x5f, 0x6b, 0x65, 0x72, 0x6e, 0x65, 0x6c, 0x00, 0x04,
    0x06, 0x6d, 0x65, 0x6d, 0x6f, 0x72, 0x79, 0x02, 0x00,
  0x09, 0x08, 0x01, 0x00, 0x41, 0x00, 0x0b, 0x02, 0x02, 0x03,
  0x0a, 0x68, 0x04,
    0x09, 0x00, 0x20, 0x00, 0x41, 0x03, 0x6c, 0x10, 0x00, 0x0b,
    0x0b, 0x00, 0x20, 0x00, 0x41, 0x11, 0x6a, 0x41, 0xda, 0x00, 0x73, 0x0b,
    0x0a, 0x00, 0x20, 0x00, 0x41, 0x05, 0x6c, 0x41, 0x33, 0x73, 0x0b,
    0x45, 0x01, 0x04, 0x7f, 0x02, 0x40, 0x03, 0x40,
      0x20, 0x03, 0x20, 0x01, 0x48, 0x45, 0x0d, 0x01,
      0x20, 0x00, 0x20, 0x03, 0x41, 0x02, 0x74, 0x6a, 0x21, 0x05,
      0x20, 0x05, 0x28, 0x02, 0x00,
      0x20, 0x03, 0x20, 0x02, 0x6a, 0x41, 0x01, 0x71,
      0x11, 0x00, 0x00, 0x22, 0x06,
      0x20, 0x05, 0x20, 0x06, 0x36, 0x02, 0x00,
      0x20, 0x04, 0x6a, 0x21, 0x04,
      0x20, 0x03, 0x41, 0x01, 0x6a, 0x21, 0x03,
      0x0c, 0x00,
    0x0b, 0x0b, 0x20, 0x04, 0x0b,
]);

function nextPrng(state) {
  let x = state | 0;
  x ^= x << 13;
  x ^= x >>> 17;
  x ^= x << 5;
  return x >>> 0;
}

function multiplyMatrices(out, offset, left, right) {
  for (let row = 0; row < 4; row++) {
    for (let column = 0; column < 4; column++) {
      let value = 0;
      for (let i = 0; i < 4; i++) {
        value += left[row * 4 + i] * right[i * 4 + column];
      }
      out[offset + row * 4 + column] = value;
    }
  }
}

function createDraw(id) {
  const matrix = new Float32Array(16);
  matrix.set([1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, id, id / 3, 0, 1]);
  return {
    id,
    layer: id & 3,
    depth: ((id * 17) % 31) * 0.25,
    matrix,
    opacity: 1,
    visible: true,
    texture: id & 7,
    tag: `assets/bundles/sprite_${String(id).padStart(2, '0')}.png?v=${(id % 5) + 1}`,
  };
}

function createBatcher() {
  const batch = {draws: 0, program: 0, texture: 0};
  return function push(draw, frame) {
    batch.program = draw.opacity < 1 ? 1 : 0;
    batch.texture = draw.texture;
    batch.draws += Number(draw.visible);
    return (batch.draws + batch.program + batch.texture + frame) & 255;
  };
}

// Pure-JS UTF-8 codec matching Unity/Cocos string-buffer interop (ICU-free).
function encodeUtf8(text, out) {
  let pos = 0;
  for (let i = 0; i < text.length && pos + 3 < out.length; i++) {
    const code = text.charCodeAt(i);
    if (code < 0x80) {
      out[pos++] = code;
    } else if (code < 0x800) {
      out[pos++] = 0xc0 | (code >> 6);
      out[pos++] = 0x80 | (code & 0x3f);
    } else {
      out[pos++] = 0xe0 | (code >> 12);
      out[pos++] = 0x80 | ((code >> 6) & 0x3f);
      out[pos++] = 0x80 | (code & 0x3f);
    }
  }
  return pos;
}

function decodeUtf8(bytes, length) {
  const chars = [];
  let i = 0;
  while (i < length) {
    const b0 = bytes[i++];
    if (b0 < 0x80) {
      chars.push(b0);
    } else if ((b0 & 0xe0) === 0xc0 && i < length) {
      chars.push(((b0 & 0x1f) << 6) | (bytes[i++] & 0x3f));
    } else if ((b0 & 0xf0) === 0xe0 && i + 1 < length) {
      const b1 = bytes[i++];
      const b2 = bytes[i++];
      chars.push(((b0 & 0x0f) << 12) | ((b1 & 0x3f) << 6) | (b2 & 0x3f));
    }
  }
  return String.fromCharCode.apply(null, chars);
}

// Polymorphic ECS component hierarchy (Cocos Creator / game loop pattern).
class Component {
  constructor(id) {
    this.id = id;
    this.enabled = true;
  }
  update(dt, frame) {
    return (this.id + frame + Math.floor(dt * 1000)) | 0;
  }
}

class TransformComponent extends Component {
  constructor(id) {
    super(id);
    this.x = id * 0.5;
    this.y = id * 0.25;
    this.angle = (id % 12) * 0.1;
  }
  update(dt, frame) {
    this.angle += dt;
    const c = Math.cos(this.angle);
    const s = Math.sin(this.angle);
    const nx = this.x * c - this.y * s;
    const ny = this.x * s + this.y * c;
    this.x = Math.fround(nx * 0.99 + 0.1);
    this.y = Math.fround(ny * 0.99 + 0.05);
    return (Math.trunc(Math.hypot(this.x, this.y) * 16) + Math.imul(frame, 3)) | 0;
  }
}

class SpriteComponent extends Component {
  constructor(id) {
    super(id);
    this.atlas = id & 3;
    this.uv = new Float32Array([0, 0, 1, 1]);
  }
  update(dt, frame) {
    this.uv[0] = ((frame + this.id) & 15) / 16;
    this.uv[2] = this.uv[0] + 0.0625;
    return ((this.atlas << 4) ^ Math.round((this.uv[2] + dt) * 100)) | 0;
  }
}

class PhysicsComponent extends Component {
  constructor(id) {
    super(id);
    this.vx = (id % 7) - 3;
    this.vy = (id % 5) - 2;
    this.mass = 1 + (id & 3) * 0.5;
  }
  update(dt, frame) {
    const accel = Math.atan2(this.vy + 0.1, this.vx + 0.2);
    this.vx = (this.vx + Math.cos(accel) * dt) * 0.98;
    this.vy = (this.vy + Math.sin(accel) * dt) * 0.98;
    const energy = Math.sqrt(Math.abs(this.vx * this.vx + this.vy * this.vy) * this.mass);
    return (Math.ceil(energy * 32) + Math.clz32((frame + 1) | 0)) | 0;
  }
}

class AudioComponent extends Component {
  constructor(id) {
    super(id);
    this.gain = 0.75;
    this.channel = id % 6;
  }
  update(dt, frame) {
    this.gain = Math.min(1, Math.max(0.1, this.gain + ((frame & 1) ? dt : -dt)));
    return (Math.floor(Math.exp(this.gain) * 10) + Math.floor(Math.log(this.channel + 2) * 10)) | 0;
  }
}

function* walkComponents(groups) {
  for (let i = 0; i < groups.length; i++) {
    const list = groups[i];
    for (let j = 0; j < list.length; j++) {
      yield list[j];
    }
  }
}

const ASSET_RE = /^assets\/bundles\/([a-z0-9_]+)\.(png|json|bin)\?v=(\d+)$/;
const TOKEN_RE = /\{(\w+)\}/g;

function exerciseDataAndStrings(frame, draws, utf8Buf, packetView, cacheMap, tagSet, metaWeak, reactiveState) {
  let acc = 0;
  // DataView binary packet pack/unpack + TypedArray variants.
  const count = Math.min(24, draws.length);
  for (let i = 0; i < count; i++) {
    const off = i * 16;
    const draw = draws[i];
    packetView.setUint16(off, draw.id, true);
    packetView.setUint16(off + 2, draw.texture | (draw.layer << 8), true);
    packetView.setFloat32(off + 4, draw.depth, true);
    packetView.setFloat32(off + 8, draw.opacity, true);
    packetView.setInt32(off + 12, (frame + draw.id) | 0, true);
  }
  const intView = new Int32Array(packetView.buffer, 0, count * 4);
  const u32View = new Uint32Array(packetView.buffer, 0, count * 4);
  const f64Scratch = new Float64Array(8);
  for (let i = 0; i < count; i++) {
    const off = i * 16;
    const id = packetView.getUint16(off, true);
    const depth = packetView.getFloat32(off + 4, true);
    const seq = packetView.getInt32(off + 12, true);
    f64Scratch[i & 7] += depth + (intView[i * 4 + 3] ^ u32View[i * 4]) * 0.001;
    acc = (acc + id + seq) >>> 0;
  }
  if (!ArrayBuffer.isView(packetView) || !ArrayBuffer.isView(f64Scratch)) {
    throw new Error('Unexpected buffer view state');
  }
  acc = (acc + Math.trunc(f64Scratch[frame & 7])) >>> 0;

  // JSON stringify/parse + reviver on game payload.
  const payload = {
    frame,
    room: `room_${frame & 7}`,
    players: [
      {id: 100 + (frame & 15), score: frame * 13, ready: (frame & 1) === 0},
      {id: 200 + (frame & 15), score: frame * 17, ready: true},
    ],
    locale: frame & 1 ? 'ar' : 'en',
  };
  const encodedJson = JSON.stringify(payload);
  const parsed = JSON.parse(encodedJson, (key, value) => (key === 'score' ? value + 1 : value));
  acc = (acc + parsed.players[0].score + parsed.players[1].score + encodedJson.length) >>> 0;

  // String/RegExp/UTF-8 roundtrip (including Arabic and CJK code points).
  const sampleText = `${payload.room}:مرحبا:${parsed.players[0].score}:جلسات`;
  const byteLen = encodeUtf8(sampleText, utf8Buf);
  const decoded = decodeUtf8(utf8Buf, byteLen);
  if (decoded !== sampleText) throw new Error('UTF-8 roundtrip mismatch');
  acc = (acc + byteLen + decoded.indexOf(':')) >>> 0;

  for (let i = 0; i < 12; i++) {
    const tag = draws[(frame + i) % draws.length].tag;
    const match = ASSET_RE.exec(tag);
    if (match) {
      const normalized = match[1].toUpperCase().toLowerCase().trim();
      const substituted = 'item:{name}:{ver}'.replace(TOKEN_RE, (_, token) => (
        token === 'name' ? normalized : match[3]
      ));
      const parts = substituted.split(':');
      acc = (acc + parts.join('-').length + (tag.startsWith('assets/') ? 1 : 0)) >>> 0;
    }
  }

  // Collections: Map / Set / WeakMap / Object.* / Proxy / defineProperty.
  const key = `k_${frame & 31}`;
  cacheMap.set(key, {frame, score: parsed.players[0].score});
  if (cacheMap.size > 24) {
    const oldest = `k_${(frame - 24) & 31}`;
    cacheMap.delete(oldest);
  }
  if (cacheMap.has(key)) acc = (acc + cacheMap.get(key).score) >>> 0;
  cacheMap.forEach((entry, k) => {
    acc = (acc + entry.frame + k.length) >>> 0;
  });

  tagSet.add(parsed.room);
  if (tagSet.size > 6) tagSet.delete(`room_${(frame - 6) & 7}`);
  for (const roomName of tagSet) acc = (acc + roomName.length) >>> 0;

  const targetDraw = draws[frame % draws.length];
  metaWeak.set(targetDraw, {touched: frame, layer: targetDraw.layer});
  const meta = metaWeak.get(targetDraw);
  const merged = Object.assign(Object.create(null), meta, {extra: frame & 15});
  Object.defineProperty(merged, 'computed', {value: frame + 7, enumerable: true});
  acc = (acc + Object.keys(merged).length + Object.values(merged).length + Object.entries(merged).length) >>> 0;

  reactiveState.tick = frame;
  acc = (acc + reactiveState.tick + Reflect.get(reactiveState, 'hits')) >>> 0;

  // Structured exception handling (invalid packet guard path).
  let guardFlag = 0;
  try {
    if ((frame & 7) === 3) throw new RangeError('packet-bound');
    guardFlag = 1;
  } catch (caught) {
    guardFlag = caught instanceof RangeError ? 2 : 0;
  } finally {
    acc = (acc + guardFlag) >>> 0;
  }
  return acc >>> 0;
}

async function workload() {
  const module = new WebAssembly.Module(wasmBytes);
  const imports = {env: {tick(value) { return (value ^ 0x35) | 0; }}};
  const draws = Array.from({length: 48}, (_, id) => createDraw(id));
  const matrices = new Float32Array(draws.length * 16);
  const commands = new Uint8Array(draws.length * 32);
  const upload = new Uint8Array(commands.length);
  const view = new Float32Array([1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 3, 4, 0, 1]);
  const utf8Buf = new Uint8Array(256);
  const packetView = new DataView(new ArrayBuffer(24 * 16));
  const push = createBatcher();

  const cacheMap = new Map();
  const tagSet = new Set();
  const metaWeak = new WeakMap();
  const backingState = {tick: 0, hits: 0};
  const reactiveState = new Proxy(backingState, {
    get(target, prop, receiver) {
      return Reflect.get(target, prop, receiver);
    },
    set(target, prop, value, receiver) {
      target.hits += 1;
      return Reflect.set(target, prop, value, receiver);
    },
  });

  const componentGroups = [
    Array.from({length: 12}, (_, i) => new TransformComponent(i)),
    Array.from({length: 12}, (_, i) => new SpriteComponent(i)),
    Array.from({length: 12}, (_, i) => new PhysicsComponent(i)),
    Array.from({length: 12}, (_, i) => new AudioComponent(i)),
  ];

  let prng = 0x13579bdf;
  let steps = 0;
  let checksum = 0;

  for (let batch = 0; batch < 12; batch++) {
    const instance = await WebAssembly.instantiate(module, imports);
    const {step, mem_kernel, memory} = instance.exports;
    if (step(7) !== ((7 * 3) ^ 0x35)) throw new Error('Unexpected Wasm result');

    // Exercise Wasm linear memory load/store + call_indirect + memory.grow.
    let memWords = new Int32Array(memory.buffer);
    for (let i = 0; i < 64; i++) {
      prng = nextPrng(prng);
      memWords[i] = (prng & 0xffff) | 0;
    }
    const k1 = mem_kernel(0, 64, batch & 1);
    const prevPages = memory.grow(1);
    if (prevPages !== 1) throw new Error('Unexpected Wasm memory page count');
    memWords = new Int32Array(memory.buffer);
    memWords.set(memWords.subarray(0, 64), 16384);
    const k2 = mem_kernel(65536, 64, (batch + 1) & 1);
    checksum = (checksum + (k1 >>> 0) + (k2 >>> 0)) >>> 0;

    await Promise.all(Array.from({length: 6}, (_, index) => Promise.resolve(index).then(async (value) => {
      const frame = batch * 6 + value;
      commands.fill(frame & 255);

      // Render-queue sort + array higher-order methods + splice/slice/concat.
      const queue = draws.slice();
      for (let i = 0; i < queue.length; i++) {
        queue[i].depth = (((queue[i].id * 17 + frame * 5) % 41) * 0.25);
      }
      queue.sort((a, b) => (a.layer - b.layer) || (a.depth - b.depth) || (a.id - b.id));
      const activeIds = queue.filter((d) => d.visible).map((d) => d.id);
      const removed = activeIds.splice(2, 3, frame & 31);
      const combined = removed.concat(activeIds.slice(0, 4));
      const reduced = combined.reduce((sum, item) => sum + item, 0);
      const hasFirst = activeIds.includes(frame & 31) && activeIds.indexOf(frame & 31) >= 0;
      const found = queue.find((d) => d.texture === (frame & 7));
      const anyHalf = queue.some((d) => d.opacity < 1);
      const allValid = queue.every((d) => d.id >= 0);
      checksum = (checksum + reduced + (hasFirst ? 1 : 0) + (found ? found.id : 0) +
                  (anyHalf ? 3 : 0) + (allValid ? 5 : 0)) >>> 0;

      // Polymorphic ECS update via generator iteration.
      for (const comp of walkComponents(componentGroups)) {
        if (comp instanceof Component && comp.enabled) {
          checksum = (checksum + (comp.update(0.016, frame) >>> 0)) >>> 0;
        }
      }

      // DataView, TypedArray, JSON, String/RegExp/UTF-8, Map/Set/WeakMap/Proxy, try/catch.
      const dataHash = exerciseDataAndStrings(
        frame, draws, utf8Buf, packetView, cacheMap, tagSet, metaWeak, reactiveState,
      );
      checksum = (checksum + dataHash) >>> 0;

      // Matrix transforms + JS<->Wasm hot dispatch.
      for (const draw of draws) {
        draw.matrix[12] = (draw.id + frame) / 5;
        draw.opacity = (frame & 7) ? 1 : 0.5;
        draw.visible = (draw.id + frame) % 13 !== 0;
        multiplyMatrices(matrices, draw.id * 16, draw.matrix, view);
        const code = push(draw, frame);
        const base = draw.id * 32;
        for (let i = 0; i < 32; i++) {
          commands[base + i] = step(code + i + (matrices[draw.id * 16 + 12] | 0));
        }
        steps += 32;
      }
      upload.set(commands.subarray(0, commands.length));
      const raced = await Promise.race([Promise.resolve(upload[frame % upload.length])]);
      checksum = (checksum + raced + Math.trunc(matrices[12])) >>> 0;
    })));
  }

  if (steps !== 110592 || checksum === 0) throw new Error('Incomplete profiling workload');
  print('MAGMA_PGO_WORKLOAD_OK', steps, checksum);
}

workload().catch((error) => { throw error; });
