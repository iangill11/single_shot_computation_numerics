#ifdef UNIT_active
// active
// Per-shot check adjacency built on the selected fault columns. Check updates
// within a phase read a common posterior and accumulate integer LLR
// differences.
#define W 8
#define STRIDE 56
#define SCALE 256.f
__device__ __forceinline__ float transform(float x) {
  float t = __expf(-fmaxf(x, .00001f));
  return x > 5.f ? 2.f * t : __logf((1.f + t) / (1.f - t));
}
extern "C" __global__ void
count_edges(const int *ptr, const unsigned short *idx, const int *pool,
            const int *cnt, int cap, int m, int *degree, int *active_phi,
            const float *prior, int *posterior, int *msg, const int *old) {
  int k = (blockIdx.x * blockDim.x + threadIdx.x) / W, lane = threadIdx.x % W,
      b = blockIdx.y;
  if (k >= cnt[b] || cnt[b] > cap)
    return;
  int v = pool[(long)b * cap + k], st = ptr[v];
  long off = (long)b * cap + k;
  float w = prior[v];
  if (k >= old[b] && !lane)
    posterior[off] = __float2int_rn(SCALE * w);
  for (int e = st + lane; e < ptr[v + 1]; e += W) {
    int r = idx[e];
    atomicAdd(degree + (long)b * m + r, 1);
    atomicAdd(active_phi + (long)b * m + r,
              __float2int_rn(1048576.f * transform(w)));
    if (k >= old[b])
      msg[off * STRIDE + e - st] = 0;
  }
}
extern "C" __global__ void fill_edges(const int *ptr, const unsigned short *idx,
                                      const int *pool, const int *cnt, int cap,
                                      int m, const int *start, int *used,
                                      int *edges, int pitch) {
  int k = (blockIdx.x * blockDim.x + threadIdx.x) / W, lane = threadIdx.x % W,
      b = blockIdx.y;
  if (k >= cnt[b] || cnt[b] > cap)
    return;
  int v = pool[(long)b * cap + k], st = ptr[v];
  for (int e = st + lane; e < ptr[v + 1]; e += W) {
    int r = idx[e];
    long off = (long)b * m + r;
    int j = atomicAdd(used + off, 1);
    edges[(long)b * pitch + start[(long)b * (m + 1) + r] + j] =
        k * STRIDE + e - st;
  }
}
extern "C" __global__ void
update_checks(const int *order, int offset, int length,
              const unsigned char *syndrome, const int *start, const int *edges,
              int pitch, const int *active_phi, const float *total, int m,
              int cap, int *messages, const int *posterior, int *delta,
              float alpha, float dust, float damp, float *signed_total) {
  int i = (blockIdx.x * blockDim.x + threadIdx.x) / W, lane = threadIdx.x % W,
      b = blockIdx.y;
  if (i >= length)
    return;
  unsigned mask = 0xffu << ((threadIdx.x & 31) & ~7);
  int r = order[offset + i], begin = start[(long)b * (m + 1) + r],
      end = start[(long)b * (m + 1) + r + 1];
  const int *list = edges + (long)b * pitch;
  long bo = (long)b * cap;
  int *message = messages + bo * STRIDE;
  float phi = 0.f;
  int sign = 0;
  for (int e = begin + lane; e < end; e += W) {
    int z = list[e];
    int q = posterior[bo + z / STRIDE] - message[z];
    phi += transform(fabsf(q / SCALE));
    sign ^= q < 0;
  }
  for (int d = W / 2; d; d >>= 1) {
    phi += __shfl_xor_sync(mask, phi, d, W);
    sign ^= __shfl_xor_sync(mask, sign, d, W);
  }
  phi += fmaxf(0.f, total[r] - active_phi[(long)b * m + r] / 1048576.f) * dust +
         .00012f;
  sign ^= syndrome[(long)b * m + r];
  if (!lane)
    signed_total[(long)b * m + r] =
        (sign ? -1.f : 1.f) * fminf(8.f, transform(phi));
  for (int e = begin + lane; e < end; e += W) {
    int z = list[e], slot = z / STRIDE, old = message[z],
        q = posterior[bo + slot] - old;
    float strength = fminf(
        16.f, transform(fmaxf(.00010f, phi - transform(fabsf(q / SCALE)))));
    float incoming = ((q < 0) ^ sign ? -alpha : alpha) * strength;
    int next = __float2int_rn((1.f - damp) * SCALE * incoming + damp * old);
    message[z] = next;
    atomicAdd(delta + bo + slot, next - old);
  }
}
extern "C" __global__ void freeze(const int *post, const int *count, int cap,
                                  unsigned char *word, float *belief) {
  int k = blockIdx.x * blockDim.x + threadIdx.x, b = blockIdx.y;
  if (k >= count[b] || count[b] > cap)
    return;
  long at = (long)b * cap + k;
  int q = post[at];
  word[at] = q < 0;
  belief[at] = q / SCALE;
}
extern "C" __global__ void compact_candidate(const int *pool, const int *count,
                                             const unsigned char *word, int cap,
                                             int nslot, int *out, int *size) {
  int k = blockIdx.x * blockDim.x + threadIdx.x, b = blockIdx.y,
      lane = threadIdx.x & 31;
  bool valid =
      k < nslot && k < count[b] && count[b] <= cap && word[(long)b * cap + k];
  unsigned vote = __ballot_sync(0xffffffff, valid);
  if (vote) {
    int base = 0;
    if (!lane)
      base = atomicAdd(size + b, __popc(vote));
    base = __shfl_sync(0xffffffff, base, 0);
    int j = base + __popc(vote & ((1u << lane) - 1));
    if (valid && j < 512)
      out[(long)b * 512 + j] = pool[(long)b * cap + k];
  }
}
extern "C" __global__ void compact_residual(const int *residual, int m,
                                            int *out, int *size) {
  int r = blockIdx.x * blockDim.x + threadIdx.x, b = blockIdx.y,
      lane = threadIdx.x & 31;
  bool valid = r < m && residual[(long)b * m + r];
  unsigned vote = __ballot_sync(0xffffffff, valid);
  if (vote) {
    int base = 0;
    if (!lane)
      base = atomicAdd(size + b, __popc(vote));
    base = __shfl_sync(0xffffffff, base, 0);
    int j = base + __popc(vote & ((1u << lane) - 1));
    if (valid && j < 161)
      out[(long)b * 161 + j] = r;
  }
}
#endif

#ifdef UNIT_colored
// colored
#include <cuda_fp16.h>
#define SHOTS 32
#define GROUPS 16

// phi is its own inverse. Beyond five, 2 exp(-x) is its leading term.
__device__ __forceinline__ float phi(float x) {
  float t = __expf(-fmaxf(x, 1.e-6f));
  return x > 5.f ? 2.f * t : __logf((1.f + t) / (1.f - t));
}

template <bool sp>
__device__ __forceinline__ void
sweep(const int *ptr, const int *col, const int *order,
      const unsigned char *syndrome, const int offset, const int n,
      const int edges, const int cap, const float alpha, __half *message,
      float *posterior) {
  const int lane = threadIdx.x, w = threadIdx.y, tile = blockIdx.y;
  const int r = order[offset + blockIdx.x], begin = ptr[r], end = ptr[r + 1];
  const int b = tile * SHOTS + lane;
  message += (long long)tile * edges * SHOTS + lane;
  posterior += (long long)tile * n * SHOTS + lane;
  float sum = 0.f, m1 = 1.e10f, m2 = 1.e10f;
  int neg = 0;
  for (int e = begin + w; e < end; e += GROUPS) {
    float v = posterior[col[e] * SHOTS] - __half2float(message[e * SHOTS]);
    float a = fabsf(v);
    neg ^= v < 0;
    if (sp)
      sum += phi(a);
    else if (a < m1) {
      m2 = m1;
      m1 = a;
    } else {
      m2 = fminf(m2, a);
    }
  }
  __shared__ float first[GROUPS][SHOTS], second[GROUPS][SHOTS];
  __shared__ int sign[GROUPS][SHOTS];
  first[w][lane] = sp ? sum : m1;
  if (!sp)
    second[w][lane] = m2;
  sign[w][lane] = neg;
  __syncthreads();
  if (w == 0) {
    int odd = syndrome[(long long)r * cap + b];
    float a = sp ? 0.f : 1.e10f, c = 1.e10f;
#pragma unroll
    for (int i = 0; i < GROUPS; i++) {
      float f = first[i][lane];
      odd ^= sign[i][lane];
      if (sp)
        a += f;
      else if (f < a) {
        c = fminf(a, second[i][lane]);
        a = f;
      } else
        c = fminf(c, f);
    }
    first[0][lane] = a;
    if (!sp)
      second[0][lane] = c;
    sign[0][lane] = odd;
  }
  __syncthreads();
  float a = first[0][lane], z = sp ? 0.f : second[0][lane];
  int odd = sign[0][lane];
  for (int e = begin + w; e < end; e += GROUPS) {
    int vslot = col[e] * SHOTS, eslot = e * SHOTS;
    float v = posterior[vslot] - __half2float(message[eslot]);
    float strength = sp ? phi(a - phi(fabsf(v))) : (fabsf(v) == a ? z : a);
// Long min-sum runs can overflow FP16 in locally satisfied regions.
// A finite edge LLR also bounds the in-place FP32 posterior.
#if LIMIT_MESSAGES
    strength = fminf(20.f, strength);
#endif
    __half updated =
        __float2half_rn(((v < 0) ^ odd ? -alpha : alpha) * strength);
    message[eslot] = updated;
    posterior[vslot] = v + __half2float(updated);
  }
}

#define ARGS                                                                   \
  const int *ptr, const int *col, const int *order,                            \
      const unsigned char *syndrome, int offset, int n, int edges, int cap,    \
      float alpha, __half *message, float *posterior
#define PASS                                                                   \
  ptr, col, order, syndrome, offset, n, edges, cap, alpha, message, posterior
extern "C" __global__ void sum_product(ARGS) { sweep<true>(PASS); }
extern "C" __global__ void min_sum(ARGS) { sweep<false>(PASS); }

extern "C" __global__ void reset(const float *weight, float *posterior, int n,
                                 int total) {
  int i = blockIdx.x * blockDim.x + threadIdx.x;
  if (i < total)
    posterior[i] = weight[(i / SHOTS) % n];
}
extern "C" __global__ void decision(const float *posterior, unsigned char *word,
                                    int n, int cap) {
  int i = blockIdx.x * blockDim.x + threadIdx.x;
  if (i < n * cap) {
    int v = i / cap, b = i % cap;
    word[i] =
        posterior[((long long)(b / SHOTS) * n + v) * SHOTS + (b % SHOTS)] < 0.f;
  }
}
#endif

#ifdef UNIT_impl_fast
// impl fast
// Each row and column index refers to the original compact physical fault matrix.
extern "C" __global__ void screen(const int *ptr,const int *rows,const short *prior,
        const short *signed_checks,int shots,int n,int cutoff,int cap,int *counts,int *pool) {
    int shot=blockIdx.x*32+(threadIdx.x&31);
    int v=blockIdx.y*8+(threadIdx.x>>5);
    if(shot>=shots||v>=n) return;
    int value=prior[v];
    for(int e=ptr[v];e<ptr[v+1];++e) value+=signed_checks[(long long)rows[e]*shots+shot];
    if(value<=cutoff) {
        int j=atomicAdd(counts+shot,1);
        if(j<cap) pool[(long long)shot*cap+j]=v;
    }
}

extern "C" __global__ void rescreen(const int *ptr,const int *rows,const short *prior,
        const short *signed_checks,const short *residual_checks,int shots,int n,
        int cut,int rcut,int cap,int *counts,int *pool) {
    int shot=blockIdx.x*32+(threadIdx.x&31), v=blockIdx.y*8+(threadIdx.x>>5);
    if(shot>=shots||v>=n) return;
    int original=prior[v],residual=original;
    for(int e=ptr[v];e<ptr[v+1];++e){
        long long i=(long long)rows[e]*shots+shot;
        original+=signed_checks[i];residual+=residual_checks[i];
    }
    if(original<=cut || residual<=rcut){
        int j=atomicAdd(counts+shot,1);
        if(j<cap)pool[(long long)shot*cap+j]=v;
    }
}

__device__ inline int magnitude(int q,const int *phi) {
    return phi[min(abs(q),4096)];
}

// Fixed-point sums are independent of the order in which CUDA fills a row.
// Checks in a layer see the same previous posterior. Their deltas are integrated
// together before advancing to the next layer.
extern "C" __global__ void infer(const int *hp,const int *hi,const short *prior,
        const int *field,const int *phi,const short *inverse,const int *order,
        const unsigned char *synd,const int *counts,const int *pool,int m,int cap,
        int edgecap,int layers,int iterations,int *base,int *lengths,int *rem,int *nrem,
        const float *dust,int *summary,short *rank_score) {
    int shot=blockIdx.x,t=threadIdx.x;
    int active=counts[shot];
    if(active>cap) {if(!t){lengths[shot]=-1;nrem[shot]=0;} return;}
    const int *vars=pool+(long long)shot*cap;
    const unsigned char *s=synd+(long long)shot*m;
    extern __shared__ int memory[];
    int *ptr=memory,*position=ptr+m+1,*noise=position+m;
    int *post=noise+m,*delta=post+cap;
    unsigned short *slot=(unsigned short *)(delta+cap);
    short *msg=(short *)(slot+edgecap);
    __shared__ int nword, nres;
    if(!t) {ptr[m]=0; nword=0; nres=0;}
    for(int r=t;r<m;r+=blockDim.x){ptr[r]=0;noise[r]=field[r];}
    __syncthreads();
    for(int j=t;j<active;j+=blockDim.x) {
        int v=vars[j]; int q=prior[v]; post[j]=q;delta[j]=0;
        for(int e=hp[v];e<hp[v+1];++e) {
            int r=hi[e];atomicAdd(ptr+r,1);atomicAdd(noise+r,-magnitude(q,phi));
        }
    }
    __syncthreads();
    // Prefix-scan contiguous row segments. Every lane writes a disjoint span.
    __shared__ int warp_totals[8];
    int first=t*m/blockDim.x,last=(t+1)*m/blockDim.x,subtotal=0;
    for(int r=first;r<last;r++)subtotal+=ptr[r];
    int accum=subtotal,lane=t&31,warp=t>>5;
    for(int step=1;step<32;step*=2){
        int other=__shfl_up_sync(0xffffffff,accum,step);
        if(lane>=step)accum+=other;
    }
    if(lane==31)warp_totals[warp]=accum;
    __syncthreads();
    int start=accum-subtotal;
    for(int k=0;k<warp;k++)start+=warp_totals[k];
    for(int r=first;r<last;r++){int n=ptr[r];ptr[r]=start;start+=n;}
    if(t==blockDim.x-1){ptr[m]=start;summary[shot]=start;}
    __syncthreads();
    if(ptr[m]>edgecap) {if(!t){lengths[shot]=-1;nrem[shot]=0;} return;}
    for(int r=t;r<m;r+=blockDim.x)position[r]=ptr[r];
    __syncthreads();
    for(int j=t;j<active;j+=blockDim.x){
        int v=vars[j];
        for(int e=hp[v];e<hp[v+1];++e){
            int pos=atomicAdd(position+hi[e],1);
            slot[pos]=j;msg[pos]=0;
        }
    }
    __syncthreads();
    for(int it=0;it<iterations;++it){
        for(int layer=0;layer<layers;++layer){
            int start=m*layer/layers,stop=m*(layer+1)/layers;
            for(int k=start+t;k<stop;k+=blockDim.x){
                int r=order[k],lo=ptr[r],end=ptr[r+1];
                int sign=s[r];int sum=__float2int_rn(max(0,noise[r])*dust[it]);
                for(int e=lo;e<end;++e){
                    int q=post[slot[e]]-msg[e];sign^=(q<0);sum+=magnitude(q,phi);
                }
                for(int e=lo;e<end;++e){
                    int j=slot[e],old=msg[e],q=post[j]-old;
                    float x=(float)max(1,sum-magnitude(q,phi));
                    unsigned key=(__float_as_uint(x)>>16)-(127u<<7);
                    int mag=inverse[min(key,4095u)];
                    int raw=(sign^(q<0))?-mag:mag;
                    int damp=it==0?2:1;
                    int next=(old*damp+raw*(8-damp))/8;
                    msg[e]=next;atomicAdd(delta+j,next-old);
                }
            }
            __syncthreads();
            for(int j=t;j<active;j+=blockDim.x){post[j]+=delta[j];delta[j]=0;}
            __syncthreads();
        }
    }
    // Independently multiply the proposed support by the source H a second time.
    for(int r=t;r<m;r+=blockDim.x)position[r]=s[r];
    __syncthreads();
    for(int j=t;j<active;j+=blockDim.x){
        rank_score[(long long)shot*cap+j]=(short)min(32000,max(-32000,post[j]));
        if(post[j]>=0)continue;
        int v=vars[j],k=atomicAdd(&nword,1);
        if(k<512)base[(long long)shot*512+k]=v;
        for(int e=hp[v];e<hp[v+1];++e)atomicXor(position+hi[e],1);
    }
    __syncthreads();
    for(int r=t;r<m;r+=blockDim.x) if(position[r]){
        int k=atomicAdd(&nres,1); if(k<160)rem[(long long)shot*161+k]=r;
    }
    __syncthreads();
    if(!t){lengths[shot]=nword<500?nword:-1; nrem[shot]=nres;}
}
#endif

#ifdef UNIT_incremental
// incremental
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
#endif

#ifdef UNIT_ordered
// ordered
// Directed messages are stored in check order during sweeps. The original
// variable edge index is used only when new candidate columns are inserted.
#define LANES 8
#define STRIDE 56
#define SCALE 256.f
extern "C" __global__ void gather_messages(const int *cells, int pitch,
                                           const int *ptr, int m, int cap,
                                           const int *previous,
                                           short *current) {
  int i = blockIdx.x * blockDim.x + threadIdx.x, b = blockIdx.y;
  if (i >= ptr[(long)b * (m + 1) + m])
    return;
  current[(long)b * pitch + i] =
      previous[(long)b * cap * STRIDE + cells[(long)b * pitch + i]];
}
extern "C" __global__ void save_messages(const int *cells, int pitch,
                                         const int *ptr, int m, int cap,
                                         int *next, const short *current) {
  int i = blockIdx.x * blockDim.x + threadIdx.x, b = blockIdx.y;
  if (i >= ptr[(long)b * (m + 1) + m])
    return;
  next[(long)b * cap * STRIDE + cells[(long)b * pitch + i]] =
      current[(long)b * pitch + i];
}
extern "C" __global__ void add_phase(int *post, int *difference, int cap,
                                     int width) {
  int k = blockIdx.x * blockDim.x + threadIdx.x, b = blockIdx.y;
  if (k >= width)
    return;
  long i = (long)b * cap + k;
  post[i] += difference[i];
  difference[i] = 0;
}
__device__ __forceinline__ float lookup(float x, const float *table) {
  unsigned val = __float_as_uint(fminf(32.f, fmaxf(.00006103515625f, x)));
  return table[(val >> 16) - ((127 - 14) << 7)];
}
extern "C" __global__ void ordered_checks(
    const int *order, int offset, int length, const unsigned char *syndrome,
    const int *start, const int *cells, int pitch, const int *active_phi,
    const float *total, int m, int cap, short *messages, const int *posterior,
    int *delta, float alpha, float dust, float damp, float *signed_total,
    const float *qtable, const float *table) {
  int i = (blockIdx.x * blockDim.x + threadIdx.x) / LANES,
      lane = threadIdx.x % LANES, b = blockIdx.y;
  if (i >= length)
    return;
  unsigned mask = 0xffu << ((threadIdx.x & 31) & ~7);
  int r = order[offset + i], begin = start[(long)b * (m + 1) + r],
      end = start[(long)b * (m + 1) + r + 1];
  const int *list = cells + (long)b * pitch;
  long base = (long)b * cap;
  short *msg = messages + (long)b * pitch;
  int neg = 0;
  float sum = 0.f;
  for (int e = begin + lane; e < end; e += LANES) {
    int slot = list[e] / STRIDE, q = posterior[base + slot] - msg[e];
    sum += qtable[min(abs(q), 4096)];
    neg ^= q < 0;
  }
  for (int d = LANES / 2; d; d >>= 1) {
    sum += __shfl_xor_sync(mask, sum, d, LANES);
    neg ^= __shfl_xor_sync(mask, neg, d, LANES);
  }
  sum += fmaxf(0.f, total[r] - active_phi[(long)b * m + r] / 1048576.f) * dust +
         .00012f;
  neg ^= syndrome[(long)b * m + r];
  if (!lane)
    signed_total[(long)b * m + r] =
        (neg ? -1.f : 1.f) * fminf(8.f, lookup(sum, table));
  for (int e = begin + lane; e < end; e += LANES) {
    int slot = list[e] / STRIDE, old = msg[e], q = posterior[base + slot] - old;
    float strength =
        fminf(16.f, lookup(sum - qtable[min(abs(q), 4096)], table));
    int nv = __float2int_rn((1.f - damp) * SCALE *
                                (((q < 0) ^ neg ? -alpha : alpha) * strength) +
                            damp * old);
    msg[e] = (short)nv;
    atomicAdd(delta + base + slot, nv - old);
  }
}
#endif

#ifdef UNIT_sparse
// sparse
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
#endif
