// Check sums use integer phi contributions so atomic accumulation is
// reproducible.
#define LANES 8
#define MAX_EDGES 56
#define PHI_SCALE 32768.f

__device__ __forceinline__ float phi(float x) {
  float z = __expf(-fmaxf(x, 0.00001f));
  return x > 5.f ? 2.f * z : __logf((1.f + z) / (1.f - z));
}
__device__ __forceinline__ int contribution(float q) {
  return __float2int_rn(PHI_SCALE * phi(fabsf(q))) |
         (q < 0.f ? (int)0x80000000u : 0);
}

// A warp looks up consecutive variables within one degree bucket.
extern "C" __global__ void
select_columns(const unsigned short *tiled, const int *off, const int *var,
               const unsigned char *degree, const float *base,
               const float *signed_weight, const unsigned char *finished,
               int rows, int n, float cutoff, unsigned char *present,
               int *counts, int *pool, int cap) {
  int v = blockIdx.x * blockDim.x + threadIdx.x, shot = blockIdx.y;
  if (finished[shot])
    return;
  int actual = -1;
  bool add = false;
  if (v < n) {
    actual = var[v];
    if (!present[(long long)shot * n + actual]) {
      float score = base[actual];
      const unsigned short *targets = tiled + off[v >> 5] + (v & 31);
      const float *sw = signed_weight + (long long)shot * rows;
      for (int j = 0; j < degree[actual]; j++)
        score += sw[targets[32 * j]];
      add = score <= cutoff;
    }
  }
  unsigned mask = __ballot_sync(0xffffffff, add);
  if (mask) {
    int start = 0, lane = threadIdx.x & 31;
    if (!lane)
      start = atomicAdd(counts + shot, __popc(mask));
    start = __shfl_sync(0xffffffff, start, 0);
    if (add) {
      int k = start + __popc(mask & ((1u << lane) - 1u));
      if (k < cap) {
        pool[(long long)shot * cap + k] = actual;
        present[(long long)shot * n + actual] = 1;
      }
    }
  }
}

extern "C" __global__ void
init_edges(const int *ptr, const unsigned short *idx, const float *prior,
           const int *pool, const int *counts, const unsigned char *done,
           int cap, int rows, int *sums, int *cavity, const int *old_count) {
  int lane = threadIdx.x % LANES,
      slot = (blockIdx.x * blockDim.x + threadIdx.x) / LANES, b = blockIdx.y;
  if (done[b] || slot < old_count[b] || slot >= counts[b] || counts[b] > cap)
    return;
  int v = pool[(long long)b * cap + slot], first = ptr[v];
  int encoded = contribution(prior[v]);
  for (int j = lane; j < ptr[v + 1] - first; j += LANES) {
    cavity[((long long)b * cap + slot) * MAX_EDGES + j] = encoded;
    atomicAdd(sums + (long long)b * rows + idx[first + j], encoded);
  }
}

extern "C" __global__ void
sweep(const int *ptr, const unsigned short *idx, const float *prior,
      const int *pool, const int *counts, const unsigned char *done,
      const unsigned char *syn, int cap, int rows, const int *prev, int *next,
      int *cavity, float scale, float noise, unsigned char *word, float *belief,
      int subgroup, int groups, float damping) {
  int lane = threadIdx.x % LANES,
      slot = (blockIdx.x * blockDim.x + threadIdx.x) / LANES, b = blockIdx.y;
  if (done[b] || slot >= counts[b] || counts[b] > cap)
    return;
  unsigned group_mask = 0xffu << ((threadIdx.x & 31) & ~7);
  int v = pool[(long long)b * cap + slot], first = ptr[v];
  if (((v * 2654435761u) >> (32 - 2)) % groups != subgroup)
    return;
  int len = ptr[v + 1] - first;
  long long start = ((long long)b * cap + slot) * MAX_EDGES;
  float incoming[MAX_EDGES / LANES], subtotal = 0.f;
  for (int j = lane; j < len; j += LANES) {
    int r = idx[first + j];
    int diff = prev[(long long)b * rows + r] - cavity[start + j];
    float magnitude = phi((diff & 0x7fffffff) * (1.f / PHI_SCALE) + noise);
    float msg =
        scale *
        ((syn[(long long)b * rows + r] ^ (diff < 0)) ? -magnitude : magnitude);
    incoming[j / LANES] = msg;
    subtotal += msg;
  }
  for (int step = LANES / 2; step; step >>= 1)
    subtotal += __shfl_xor_sync(group_mask, subtotal, step, LANES);
  float post = prior[v] + subtotal;
  if (!lane) {
    word[(long long)b * cap + slot] = post < 0.f;
    belief[(long long)b * cap + slot] = post;
  }
  for (int j = lane; j < len; j += LANES) {
    int old = cavity[start + j];
    float previous =
        (old < 0 ? -1.f : 1.f) * phi((old & 0x7fffffff) * (1.f / PHI_SCALE));
    int encoded = contribution((1.f - damping) * (post - incoming[j / LANES]) +
                               damping * previous);
    cavity[start + j] = encoded;
    atomicAdd(next + (long long)b * rows + idx[first + j], encoded - old);
  }
}

extern "C" __global__ void
witness(const int *ptr, const unsigned short *idx,
        const unsigned long long *logical, const float *weights,
        const int *pool, const int *counts, const unsigned char *done,
        const unsigned char *word, int cap, int rows, int *residual,
        unsigned long long *prediction, unsigned int *cost) {
  int slot = blockIdx.x * blockDim.x + threadIdx.x, b = blockIdx.y;
  if (done[b] || slot >= counts[b] || counts[b] > cap ||
      !word[(long long)b * cap + slot])
    return;
  int v = pool[(long long)b * cap + slot];
  for (int j = ptr[v]; j < ptr[v + 1]; j++)
    atomicXor(residual + (long long)b * rows + idx[j], 1);
  atomicXor(prediction + b, logical[v]);
  atomicAdd(cost + b, __float2uint_rn(weights[v] * 256.f));
}

extern "C" __global__ void integrate(int *state, int *delta, int size) {
  int i = blockIdx.x * blockDim.x + threadIdx.x;
  if (i < size) {
    state[i] += delta[i];
    delta[i] = 0;
  }
}
