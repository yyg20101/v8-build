'use strict';

// A small i32 module exporting step(x), which calls env.tick(x * 3).
const wasmBytes = new Uint8Array([
  0x00, 0x61, 0x73, 0x6d, 1, 0, 0, 0,
  1, 6, 1, 0x60, 1, 0x7f, 1, 0x7f,
  2, 12, 1, 3, 0x65, 0x6e, 0x76, 4, 0x74, 0x69, 0x63, 0x6b, 0, 0,
  3, 2, 1, 0,
  7, 8, 1, 4, 0x73, 0x74, 0x65, 0x70, 0, 1,
  10, 11, 1, 9, 0, 0x20, 0, 0x41, 3, 0x6c, 0x10, 0, 0x0b,
]);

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
  return {id, matrix, opacity: 1, visible: true, texture: id & 7};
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

async function workload() {
  const module = new WebAssembly.Module(wasmBytes);
  const imports = {env: {tick(value) { return (value ^ 0x35) | 0; }}};
  const draws = Array.from({length: 48}, (_, id) => createDraw(id));
  const matrices = new Float32Array(draws.length * 16);
  const commands = new Uint8Array(draws.length * 32);
  const upload = new Uint8Array(commands.length);
  const view = new Float32Array([1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 3, 4, 0, 1]);
  const push = createBatcher();
  let steps = 0;
  let checksum = 0;
  for (let batch = 0; batch < 16; batch++) {
    const {step} = (await WebAssembly.instantiate(module, imports)).exports;
    if (step(7) !== ((7 * 3) ^ 0x35)) throw new Error('Unexpected Wasm result');
    await Promise.all(Array.from({length: 6}, (_, index) => Promise.resolve(index).then((value) => {
      const frame = batch * 6 + value;
      commands.fill(frame & 255);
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
      checksum = (checksum + upload[frame % upload.length] + Math.trunc(matrices[12])) >>> 0;
    })));
  }
  if (steps !== 147456 || checksum === 0) throw new Error('Incomplete profiling workload');
  print('MAGMA_PGO_WORKLOAD_OK', steps, checksum);
}

workload().catch((error) => { throw error; });
