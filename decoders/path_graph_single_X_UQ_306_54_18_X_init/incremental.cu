// Expand an active graph only from checks whose cavity evidence can admit a
// new column. The least signed check owns its column, including a row-ID tie.
extern "C" __global__ void expand(const int *rp, const int *ri, const int *vp,
                                  const unsigned short *vi, const float *prior,
                                  const float *signed_check, int m, int n,
                                  float threshold, float cutoff,
                                  unsigned char *present, int *counts,
                                  int *pool, int cap) {
  int r = (blockIdx.x * blockDim.x + threadIdx.x) / 32, b = blockIdx.y,
      lane = threadIdx.x & 31;
  if (r >= m)
    return;
  const float *sc = signed_check + (long)b * m;
  float local = sc[r];
  if (local > threshold)
    return;
  for (int chunk = rp[r]; chunk < rp[r + 1]; chunk += 32) {
    int e = chunk + lane;
    int v = -1;
    bool hit = false;
    if (e < rp[r + 1]) {
      v = ri[e];
      int lo = vp[v], hi = vp[v + 1];
      if (!present[(long)b * n + v] &&
          prior[v] + (hi - lo) * local <= cutoff + .002f) {
        float gain = prior[v];
        int owner = r;
        for (int j = lo; j < hi; j++) {
          int other = vi[j];
          float msg = sc[other];
          if (msg < local || (msg == local && other < r)) {
            owner = -1;
            break;
          }
          gain += msg;
        }
        hit = owner >= 0 && gain <= cutoff;
      }
    }
    unsigned mask = __ballot_sync(0xffffffff, hit);
    if (mask) {
      int start = 0;
      if (!lane)
        start = atomicAdd(counts + b, __popc(mask));
      start = __shfl_sync(0xffffffff, start, 0);
      if (hit) {
        int pos = start + __popc(mask & ((1u << lane) - 1));
        if (pos < cap) {
          pool[(long)b * cap + pos] = v;
          present[(long)b * n + v] = 1;
        }
      }
    }
  }
}
extern "C" __global__ void new_degree(const int *vp, const unsigned short *vi,
                                      const int *pool, const int *count,
                                      const int *old, int cap, int m,
                                      int *required) {
  int j = (blockIdx.x * blockDim.x + threadIdx.x) / 8, lane = threadIdx.x & 7,
      b = blockIdx.y, k = old[b] + j;
  if (k >= count[b] || count[b] > cap)
    return;
  int v = pool[(long)b * cap + k];
  for (int e = vp[v] + lane; e < vp[v + 1]; e += 8)
    atomicAdd(required + (long)b * m + vi[e], 1);
}
extern "C" __global__ void
insert(const int *vp, const unsigned short *vi, const int *pool,
       const int *count, const int *old, const float *weight, const int *phi,
       int m, int cap, const int *start, int *used, int pitch,
       unsigned short *slots, short *msg, int *post, int *covered) {
  int j = (blockIdx.x * blockDim.x + threadIdx.x) / 8, lane = threadIdx.x & 7,
      b = blockIdx.y, k = old[b] + j;
  if (k >= count[b] || count[b] > cap)
    return;
  int v = pool[(long)b * cap + k];
  if (!lane)
    post[(long)b * cap + k] = __float2int_rn(256.f * weight[v]);
  for (int e = vp[v] + lane; e < vp[v + 1]; e += 8) {
    int r = vi[e];
    long rr = (long)b * m + r;
    int off = atomicAdd(used + rr, 1);
    long p = (long)b * pitch + start[(long)b * (m + 1) + r] + off;
    slots[p] = k;
    msg[p] = 0;
    atomicAdd(covered + rr, phi[v]);
  }
}
extern "C" __global__ void
move_rows(const int *oldstart, int oldpitch, const int *used,
          const unsigned short *oldslot, const short *oldmsg, const int *start,
          int pitch, int m, unsigned short *slot, short *msg) {
  int r = (blockIdx.x * blockDim.x + threadIdx.x) / 8, lane = threadIdx.x & 7,
      b = blockIdx.y;
  if (r >= m)
    return;
  long a = (long)b * oldpitch + oldstart[(long)b * (m + 1) + r],
       d = (long)b * pitch + start[(long)b * (m + 1) + r];
  for (int i = lane; i < used[(long)b * m + r]; i += 8) {
    slot[d + i] = oldslot[a + i];
    msg[d + i] = oldmsg[a + i];
  }
}
__device__ __forceinline__ float lookup(float x, const float *table) {
  unsigned val = __float_as_uint(fminf(32.f, fmaxf(.00006103515625f, x)));
  return table[(val >> 16) - ((127 - 14) << 7)];
}
extern "C" __global__ void increment_checks(
    const int *order, int offset, int length, const unsigned char *syndrome,
    const int *start, const int *used, const unsigned short *cells, int pitch,
    const int *active_phi, const float *total, int m, int cap, short *messages,
    const int *posterior, int *delta, float alpha, float dust, float damp,
    float *signed_total, const float *qtable, const float *table) {
  int i = (blockIdx.x * blockDim.x + threadIdx.x) / 8, lane = threadIdx.x % 8,
      b = blockIdx.y;
  if (i >= length)
    return;
  unsigned mask = 0xffu << ((threadIdx.x & 31) & ~7);
  int r = order[offset + i], begin = start[(long)b * (m + 1) + r],
      end = begin + used[(long)b * m + r];
  const unsigned short *list = cells + (long)b * pitch;
  long base = (long)b * cap;
  short *msg = messages + (long)b * pitch;
  int neg = 0;
  float sum = 0.f;
  for (int e = begin + lane; e < end; e += 8) {
    int slot = list[e], q = posterior[base + slot] - msg[e];
    sum += qtable[min(abs(q), 4096)];
    neg ^= q < 0;
  }
  for (int d = 8 / 2; d; d >>= 1) {
    sum += __shfl_xor_sync(mask, sum, d, 8);
    neg ^= __shfl_xor_sync(mask, neg, d, 8);
  }
  sum += fmaxf(0.f, total[r] - active_phi[(long)b * m + r] / 1048576.f) * dust +
         .00012f;
  neg ^= syndrome[(long)b * m + r];
  if (!lane)
    signed_total[(long)b * m + r] =
        (neg ? -1.f : 1.f) * fminf(8.f, lookup(sum, table));
  for (int e = begin + lane; e < end; e += 8) {
    int slot = list[e], old = msg[e], q = posterior[base + slot] - old;
    float strength =
        fminf(16.f, lookup(sum - qtable[min(abs(q), 4096)], table));
    int nv = __float2int_rn((1.f - damp) * 256.f *
                                (((q < 0) ^ neg ? -alpha : alpha) * strength) +
                            damp * old);
    msg[e] = (short)nv;
    atomicAdd(delta + base + slot, nv - old);
  }
}
