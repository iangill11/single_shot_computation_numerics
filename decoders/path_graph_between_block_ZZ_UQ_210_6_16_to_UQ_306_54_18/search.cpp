#ifdef UNIT_affine
// affine
// Solve the binary parity equations on a likelihood-ordered list of fault
// columns. Null vectors with disjoint support in the objective can be minimized
// independently.
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <iterator>
#include <limits>
#include <numeric>
#include <vector>
using std::vector;
static vector<int> symmetric(const vector<int> &a, const vector<int> &b) {
  vector<int> c;
  c.reserve(a.size() + b.size());
  std::set_symmetric_difference(a.begin(), a.end(), b.begin(), b.end(),
                                std::back_inserter(c));
  return c;
}
static int root(vector<int> &p, int v) {
  while (p[v] != v) {
    p[v] = p[p[v]];
    v = p[v];
  }
  return v;
}
extern "C" int affine(int rows, int n, const int *ptr, const int *idx,
                      const float *weight, const unsigned char *syn,
                      const int *candidates, int count, unsigned char *result,
                      int *stats, int exact_limit) {
  // first to limit intermediate fill without changing the binary equations.
  vector<int> incidence(rows), order(rows), rank(rows);
  for (int j = 0; j < count; j++)
    for (int k = ptr[candidates[j]]; k < ptr[candidates[j] + 1]; k++)
      incidence[idx[k]]++;
  std::iota(order.begin(), order.end(), 0);
  std::stable_sort(order.begin(), order.end(),
                   [&](int a, int b) { return incidence[a] < incidence[b]; });
  for (int i = 0; i < rows; i++) {
    rank[order[i]] = i;
    if (syn[order[i]] && !incidence[order[i]])
      return 0;
  }
  vector<int> pivot(rows, -1), freevars;
  vector<vector<int>> basis(count), eliminated(count);
  int n_piv = 0;
  for (int j = 0; j < count; j++) {
    int col = candidates[j];
    vector<int> cells;
    cells.reserve(ptr[col + 1] - ptr[col]);
    for (int i = ptr[col]; i < ptr[col + 1]; i++)
      cells.push_back(rank[idx[i]]);
    std::sort(cells.begin(), cells.end());
    while (!cells.empty()) {
      int p = pivot[cells[0]];
      if (p < 0) {
        pivot[cells[0]] = j;
        n_piv++;
        break;
      }
      eliminated[j].push_back(p);
      cells = symmetric(cells, basis[p]);
    }
    if (cells.empty())
      freevars.push_back(j);
    basis[j] = std::move(cells);
  }
  vector<uint8_t> x(count, 0);
  vector<int> r;
  for (int k = 0; k < rows; k++)
    if (syn[order[k]])
      r.push_back(k);
  while (!r.empty()) {
    int p = pivot[r[0]];
    if (p < 0)
      return 0;
    x[p] ^= 1;
    r = symmetric(r, basis[p]);
  }
  // The pivot columns contain previous forward eliminations. Back-substitute
  // to recover a word in the supplied original fault coordinates.
  for (int j = count - 1; j >= 0; j--)
    if (x[j])
      for (int p : eliminated[j])
        x[p] ^= 1;
  vector<vector<int>> cycles(freevars.size()), affected(count);
  vector<int> parent(freevars.size());
  std::iota(parent.begin(), parent.end(), 0);
  vector<uint8_t> y(count);
  for (int f = 0; f < (int)freevars.size(); f++) {
    int start = freevars[f];
    y[start] = 1;
    for (int j = start; j >= 0; j--)
      if (y[j]) {
        y[j] = 0;
        cycles[f].push_back(j);
        for (int p : eliminated[j])
          y[p] ^= 1;
        if (!affected[j].empty())
          parent[root(parent, f)] = root(parent, affected[j][0]);
        affected[j].push_back(f);
      }
  }
  vector<vector<int>> comps(freevars.size());
  for (int f = 0; f < (int)cycles.size(); f++)
    comps[root(parent, f)].push_back(f);
  int largest = 0, heuristic = 0;
  for (const auto &comp : comps) {
    int d = comp.size();
    if (!d)
      continue;
    largest = std::max(largest, d);
    if (d <= exact_limit) {
      // Walsh transform of the linear objective in the free-variable signs.
      vector<double> table(size_t(1) << d, 0.);
      vector<int> mask(count);
      for (int k = 0; k < d; k++)
        for (int j : cycles[comp[k]])
          mask[j] |= 1 << k;
      for (int j = 0; j < count; j++)
        if (mask[j])
          table[mask[j]] += (x[j] ? -1. : 1.) * weight[candidates[j]];
      for (int step = 1; step < (int)table.size(); step *= 2)
        for (int lo = 0; lo < (int)table.size(); lo += 2 * step)
          for (int j = lo; j < lo + step; j++) {
            double a = table[j], b = table[j + step];
            table[j] = a + b;
            table[j + step] = a - b;
          }
      int best = std::max_element(table.begin(), table.end()) - table.begin();
      for (int k = 0; k < d; k++)
        if (best & (1 << k))
          for (int j : cycles[comp[k]])
            x[j] ^= 1;
    } else {
      heuristic++;
      for (int it = 0; it < 24; it++) {
        double best = -1e-6;
        int flip = -1;
        for (int f : comp) {
          double delta = 0.;
          for (int j : cycles[f])
            delta += (x[j] ? -1. : 1.) * weight[candidates[j]];
          if (delta < best) {
            flip = f;
            best = delta;
          }
        }
        if (flip < 0)
          break;
        for (int j : cycles[flip])
          x[j] ^= 1;
      }
    }
  }
  for (int j = 0; j < count; j++)
    result[j] = x[j];
  stats[0] = n_piv;
  stats[1] = freevars.size();
  stats[2] = largest;
  stats[3] = heuristic;
  return 1;
}
#endif

#ifdef UNIT_impl_serial
// impl serial
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <vector>
#include <cstring>
#include <limits>

// Quantized serial sum-product with row-local leave-one-out check messages.
// The likelihood arrays can differ by shot when the opposite detector block is observed.
extern "C" int serial_bp(int m,int n,const int *rp,const int *ci,const uint8_t *s,
        const float *weights,const int *order,const int *lut,const short *inverse,
        int iterations,int sumproduct,int damping,float *soft,uint8_t *hard) {
    std::vector<short> visit(rp[m]);
    std::vector<int> post(n), saved(n);
    for(int v=0;v<n;++v)post[v]=std::lround(128.0f*weights[v]);
    int best=m+1;
    for(int it=0;it<iterations;++it){
        for(int k=0;k<m;++k){
            int r=order[k], parity=s[r],begin=rp[r],end=rp[r+1];
            int64_t total=0;
            int m1=4096,m2=4096;
            for(int e=begin;e<end;++e){
                int q=post[ci[e]]-visit[e];parity^=q<0;
                int mag=std::min(4096,std::abs(q));
                if(it<sumproduct)total+=lut[mag];
                else if(mag<m1){m2=m1;m1=mag;}else if(mag<m2)m2=mag;
            }
            for(int e=begin;e<end;++e){
                int v=ci[e],q=post[v]-visit[e],a=std::min(4096,std::abs(q));
                int mag;
                if(it<sumproduct){
                    float x=static_cast<float>(std::max<int64_t>(1,total-lut[a]));
                    unsigned bits;std::memcpy(&bits,&x,4);
                    mag=inverse[std::min(4095u,(bits>>16)-(127u<<7))];
                }else mag=(a==m1?m2:m1)*7/8;
                mag=std::min(2560,mag);
                int msg=(parity^(q<0))?-mag:mag;
                int den=it<2?std::max(damping,3):damping;
                msg=(msg*(8-den)+visit[e]*den)/8;
                post[v]=q+msg;visit[e]=msg;
            }
        }
        int violations=0;
        for(int r=0;r<m;++r){
            int p=s[r];for(int e=rp[r];e<rp[r+1];++e)p^=post[ci[e]]<0;
            violations+=p;
        }
        if(violations<best || violations==0){best=violations;saved=post;}
        if(!violations)break;
    }
    for(int v=0;v<n;++v){soft[v]=saved[v]/128.f;hard[v]=saved[v]<0;}
    return best;
}

// Ordered-statistics completion on the original H. Each pivot carries its
// representation in original fault-column coordinates; back-substitution
// yields a checkable correction even when the screened lists miss a fault.
extern "C" int osd(int m,int n,const int *cp,const int *ri,const uint8_t *s,
        const int *order,const uint8_t *hard,const float *weights,int max_extra,uint8_t *output){
    int width=(m+63)/64;
    std::vector<uint64_t> col(m*width),track(m*width),rhs(width),x(width),v(width),a(width);
    std::vector<int> pivot(m,-1),columns(m),affected;
    std::copy_n(hard,n,output);
    for(int r=0;r<m;r++)if(s[r])rhs[r>>6]^=uint64_t(1)<<(r&63);
    for(int j=0;j<n;j++)if(hard[j])
        for(int e=cp[j];e<cp[j+1];e++)rhs[ri[e]>>6]^=uint64_t(1)<<(ri[e]&63);
    auto high=[&](const std::vector<uint64_t> &z,int k){
        for(int p=k;p>=0;--p)if(z[p])return 64*p+63-__builtin_clzll(z[p]);
        return -1;
    };
    auto flip=[&](const std::vector<uint64_t>& coeff,int rank,int extra){
        affected.clear();
        for(int k=0;k<(rank+63)/64;++k)
            for(auto u=coeff[k];u;u&=u-1)affected.push_back(columns[64*k+__builtin_ctzll(u)]);
        float difference=0;
        if(extra>=0)affected.push_back(extra);
        for(int j:affected)difference+=(output[j]?-1.f:1.f)*weights[j];
        if(extra<0||difference<-.0001f)for(int j:affected)output[j]^=1;
    };
    int target=high(rhs,width-1),rank=0,extra=0;
    for(int j=0;j<n;++j){
        if(target<0&&extra++>=max_extra)break;
        int idx=order[j];std::fill(v.begin(),v.end(),0);std::fill(a.begin(),a.end(),0);
        for(int e=cp[idx];e<cp[idx+1];++e)v[ri[e]>>6]^=uint64_t(1)<<(ri[e]&63);
        int lead=high(v,width-1);
        while(lead>=0&&pivot[lead]>=0){
            int id=pivot[lead];
            for(int k=0;k<=(lead>>6);++k)v[k]^=col[id*width+k];
            for(int k=0;k<=(id>>6);++k)a[k]^=track[id*width+k];
            lead=high(v,lead>>6);
        }
        if(lead<0){
            if(target<0)flip(a,rank,idx);
            continue;
        }
        pivot[lead]=rank;columns[rank]=idx;a[rank>>6]^=uint64_t(1)<<(rank&63);
        std::copy(v.begin(),v.end(),col.begin()+rank*width);
        std::copy(a.begin(),a.end(),track.begin()+rank*width);
        ++rank;
        if(target<0)continue;
        while(target>=0&&pivot[target]>=0){
            int id=pivot[target];
            for(int k=0;k<=(target>>6);++k)rhs[k]^=col[id*width+k];
            for(int k=0;k<=(id>>6);++k)x[k]^=track[id*width+k];
            target=high(rhs,target>>6);
        }
        if(target<0)flip(x,rank,-1);
    }
    return target<0;
}
#endif

#ifdef UNIT_listfit
// listfit
// Solve Hx=s on a GPU-proposed shortlist. Degree-one rows fix their variable;
// the affine optimizer only sees the part left after these exact implications.
#include <algorithm>
#include <atomic>
#include <cstdint>
#include <thread>
#include <vector>
extern "C" int affine(int, int, const int *, const int *, const float *,
                      const unsigned char *, const int *, int, unsigned char *,
                      int *, int);
namespace {
struct Fit {
  int m, n;
  const int *ptr, *rows;
  const float *weights;
  std::vector<int> frequency, owner, queue, rank, kept, core;
  std::vector<uint8_t> residual, flags, chosen;
  Fit(int m, int n, const int *hp, const int *hi, const float *w)
      : m(m), n(n), ptr(hp), rows(hi), weights(w), frequency(m), owner(m),
        rank(n, 1000000), residual(m) {}
  int trial(const uint8_t *syndrome, const std::vector<int> &order, int limit,
            int *out) {
    limit = std::min(limit, int(order.size()));
    std::copy_n(syndrome, m, residual.begin());
    std::fill(frequency.begin(), frequency.end(), 0);
    std::fill(owner.begin(), owner.end(), 0);
    flags.assign(limit, 0);
    queue.clear();
    kept.clear();
    core.clear();
    for (int j = 0; j < limit; j++) {
      int v = order[j];
      for (int e = ptr[v]; e < ptr[v + 1]; e++) {
        int r = rows[e];
        frequency[r]++;
        owner[r] ^= j;
      }
    }
    for (int r = 0; r < m; r++) {
      if (!frequency[r] && residual[r])
        return -1;
      if (frequency[r] == 1)
        queue.push_back(r);
    }
    for (size_t p = 0; p < queue.size(); p++) {
      int r = queue[p];
      if (frequency[r] != 1)
        continue;
      int j = owner[r], v = order[j];
      uint8_t bit = residual[r];
      flags[j] = 1;
      if (bit)
        kept.push_back(v);
      for (int e = ptr[v]; e < ptr[v + 1]; e++) {
        int k = rows[e];
        residual[k] ^= bit;
        owner[k] ^= j;
        if (--frequency[k] == 1)
          queue.push_back(k);
        if (!frequency[k] && residual[k])
          return -1;
      }
    }
    for (int j = 0; j < limit; j++)
      if (!flags[j])
        core.push_back(order[j]);
    if (!core.empty()) {
      chosen.assign(core.size(), 0);
      int stats[4] = {};
      if (!affine(m, n, ptr, rows, weights, residual.data(), core.data(),
                  core.size(), chosen.data(), stats, 12))
        return -1;
      for (size_t j = 0; j < core.size(); j++)
        if (chosen[j])
          kept.push_back(core[j]);
    }
    if (kept.size() >= 512)
      return -1;
    std::copy(kept.begin(), kept.end(), out);
    return kept.size();
  }
  int run(const uint8_t *s, int blocks, int width, const int *lists,
          int *answer, int *mode) {
    std::vector<int> order;
    for (int b = 0; b < blocks; b++)
      for (int i = 0; i < width; i++) {
        int v = lists[b * width + i];
        if (v < 0)
          continue;
        if (rank[v] == 1000000)
          order.push_back(v);
        rank[v] = std::min(rank[v], i);
      }
    std::sort(order.begin(), order.end(), [&](int x, int y) {
      return rank[x] == rank[y] ? x < y : rank[x] < rank[y];
    });
    for (int v : order)
      rank[v] = 1000000;
    const int sizes[] = {450, 850, 1400};
    int best = -1;
    double bestcost = 1e50;
    int candidate[512];
    for (int k = 0; k < 3; k++) {
      int n = trial(s, order, sizes[k], candidate);
      if (n >= 0) {
        double cost = 0.;
        for (int j = 0; j < n; j++)
          cost += weights[candidate[j]];
        if (cost < bestcost) {
          bestcost = cost;
          best = n;
          std::copy_n(candidate, n, answer);
          *mode = k + 1;
        }
        if (k >= 1)
          break;
      }
      if (sizes[k] >= int(order.size()))
        break;
    }
    return best;
  }
};
} // namespace
extern "C" void fit_batch(int m, int n, const int *hp, const int *hi,
                          const float *w, int B, const uint8_t *syndrome,
                          int blocks, int width, const int *lists, int *out,
                          int *length, int *mode, int threads) {
  std::atomic<int> next(0);
  std::vector<std::thread> workers;
  for (int k = 0; k < std::min(B, threads); k++)
    workers.emplace_back([&] {
      Fit fit(m, n, hp, hi, w);
      for (int b; (b = next++) < B;)
        length[b] =
            fit.run(syndrome + long(b) * m, blocks, width,
                    lists + long(b) * blocks * width, out + b * 512, mode + b);
    });
  for (auto &worker : workers)
    worker.join();
}
#endif

#ifdef UNIT_meter
// meter
// Exact conditional readout decoder. Each component has a few coupled parity
// sums.
#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdint>
#include <limits>
#include <thread>
#include <unordered_map>
#include <vector>
using std::vector;
struct Geometry {
  int n, m, ns;
  vector<int> sel, rowptr, rowval, colptr, colval, comp, gp, gv, link, inverse,
      which;
  vector<uint64_t> rowkey, colkey, logical;
  vector<float> w, groupweight;
  vector<int> logical_link;
  std::unordered_multimap<uint64_t, int> buckets;
  Geometry(int n_, int m_, int k, int nc, int ng, int nl, const int *selected,
           const int *rp, const int *rv, const uint64_t *rk, const int *cp,
           const int *cv, const uint64_t *ck, const int *components,
           const int *group_ptr, const int *group_members, const int *coupling,
           const float *weights, const uint64_t *logs)
      : n(n_), m(m_), ns(k), sel(selected, selected + k),
        rowptr(rp, rp + m + 1), rowval(rv, rv + rp[m]), colptr(cp, cp + n + 1),
        colval(cv, cv + cp[n]), comp(components, components + 2 * nc),
        gp(group_ptr, group_ptr + ng + 1),
        gv(group_members, group_members + group_ptr[ng]),
        link(coupling, coupling + nl), inverse(n, -1), which(ns, -1),
        rowkey(rk, rk + m), colkey(ck, ck + n), logical(logs, logs + n),
        w(weights, weights + n) {
    for (int j = 0; j < ns; j++)
      inverse[sel[j]] = j;
    for (int j = 0; j < ng; j++)
      for (int z = gp[j]; z < gp[j + 1]; z++)
        which[gv[z]] = j;
    groupweight.assign(ng, 0.f);
    for (int j = 0; j < ng; j++)
      for (int e = gp[j]; e < gp[j + 1]; e++)
        groupweight[j] += w[sel[gv[e]]];
    vector<uint64_t> gam(ng);
    for (int g = 0; g < ng; g++)
      for (int e = gp[g]; e < gp[g + 1]; e++)
        gam[g] ^= logical[sel[gv[e]]];
    int gm = 0, lm = 0;
    for (int c = 0; c < nc; c++) {
      int dim = comp[2 * c], ex = comp[2 * c + 1];
      uint64_t logical_bit = 0;
      for (int j = 0; j < dim; j++) {
        uint64_t value = gam[gm + j];
        for (int e = 0; e < ex; e++)
          if (link[lm + j] >> e & 1)
            value ^= gam[gm + dim + e];
        if (value && logical_bit && value != logical_bit)
          std::abort();
        if (value)
          logical_bit = value;
        logical_link.push_back(link[lm + j] + (value ? (1 << ex) : 0));
      }
      gm += dim + ex;
      lm += dim;
    }
    for (int j = 0; j < n; j++)
      if (inverse[j] < 0 && colkey[j])
        buckets.emplace(colkey[j], j);
  }
  void optimize(vector<uint8_t> &bits) const {
    int groupoff = 0, linkoff = 0;
    for (unsigned c = 0; c < comp.size(); c += 2) {
      int gen = comp[c], extra = comp[c + 1], states = 1 << extra;
      float dc[80];
      bool negative = false;
      for (int g = 0; g < gen + extra; g++) {
        float value = 0;
        for (int j = gp[groupoff + g]; j < gp[groupoff + g + 1]; j++) {
          int b = gv[j];
          value += (bits[b] ? -1.f : 1.f) * w[sel[b]];
        }
        dc[g] = value;
        negative |= value < 0.f;
      }
      if (negative) {
        double best[256], next[256];
        uint64_t arg[256] = {}, narg[256];
        std::fill(best, best + states, std::numeric_limits<double>::infinity());
        best[0] = 0.;
        for (int g = 0; g < gen; g++) {
          for (int j = 0; j < states; j++) {
            int prev = j ^ link[linkoff + g];
            double v = best[prev] + dc[g];
            bool choose = v < best[j];
            next[j] = choose ? v : best[j];
            narg[j] = choose ? (arg[prev] | (uint64_t(1) << g)) : arg[j];
          }
          std::copy(next, next + states, best);
          std::copy(narg, narg + states, arg);
        }
        double lowest = 0.;
        uint64_t choice = 0;
        int finalstate = 0;
        for (int j = 0; j < states; j++) {
          double cost = best[j];
          for (int e = 0; e < extra; e++)
            if ((j >> e) & 1)
              cost += dc[gen + e];
          if (cost < lowest - 1e-5) {
            lowest = cost;
            choice = arg[j];
            finalstate = j;
          }
        }
        for (int g = 0; g < gen + extra; g++)
          if (g < gen ? ((choice >> g) & 1) : ((finalstate >> (g - gen)) & 1)) {
            for (int j = gp[groupoff + g]; j < gp[groupoff + g + 1]; j++)
              bits[gv[j]] ^= 1;
          }
      }
      groupoff += gen + extra;
      linkoff += gen;
    }
  }
  int finish(const int *residual, int nr, const int *base, int count, int *out,
             int *changes, int maxdelta) const {
    // The local correction is verified independently against the full original
    // H.
    if (nr > 160)
      return -1;
    if (nr == 0) {
      vector<float> overlap(groupweight.size(), 0.f);
      bool can_improve = false;
      for (int j = 0; j < count; j++) {
        int b = inverse[base[j]];
        if (b < 0 || which[b] < 0)
          continue;
        int g = which[b];
        overlap[g] += w[base[j]];
        if (2 * overlap[g] > groupweight[g])
          can_improve = true;
      }
      if (!can_improve) {
        std::copy_n(base, count, out);
        *changes = 0;
        return count;
      }
    }
    vector<uint8_t> met(ns, 0);
    uint64_t key = 0;
    for (int j = 0; j < count; j++)
      if (inverse[base[j]] >= 0)
        met[inverse[base[j]]] = 1;
    for (int j = 0; j < nr; j++) {
      int r = residual[j];
      key ^= rowkey[r];
      for (int z = rowptr[r]; z < rowptr[r + 1]; z++)
        met[rowval[z]] ^= 1;
    }
    int add = -1;
    if (key) {
      auto range = buckets.equal_range(key);
      double best = std::numeric_limits<double>::infinity();
      for (auto it = range.first; it != range.second; ++it) {
        int v = it->second;
        bool set = std::binary_search(base, base + count, v);
        double change = (set ? -1. : 1.) * w[v];
        for (int z = colptr[v]; z < colptr[v + 1]; z++) {
          int b = colval[z];
          change += (met[b] ? -1. : 1.) * w[sel[b]];
        }
        if (change < best || (change == best && v < add)) {
          best = change;
          add = v;
        }
      }
      if (add < 0)
        return -1;
      for (int z = colptr[add]; z < colptr[add + 1]; z++)
        met[colval[z]] ^= 1;
    }
    optimize(met);
    int length = 0, diff = 0;
    for (int j = 0; j < count; j++) {
      int v = base[j], b = inverse[v];
      if (b < 0) {
        if (v != add)
          out[length++] = v;
      } else if (!met[b])
        diff++;
    }
    if (add >= 0 && !std::binary_search(base, base + count, add)) {
      if (length == 512)
        return -1;
      out[length++] = add;
    }
    for (int b = 0; b < ns; b++)
      if (met[b]) {
        if (length == 512)
          return -1;
        out[length++] = sel[b];
        if (!std::binary_search(base, base + count, sel[b]))
          diff++;
      }
    *changes = diff + (add >= 0);
    return *changes > maxdelta ? -1 : length;
  }
};
extern "C" void *make_geometry(int n, int m, int k, int nc, int ng, int nl,
                               const int *sel, const int *rp, const int *rv,
                               const uint64_t *rk, const int *cp, const int *cv,
                               const uint64_t *ck, const int *co, const int *gp,
                               const int *gv, const int *link, const float *w,
                               const uint64_t *l) {
  return new Geometry(n, m, k, nc, ng, nl, sel, rp, rv, rk, cp, cv, ck, co, gp,
                      gv, link, w, l);
}
extern "C" void destroy_geometry(void *p) { delete static_cast<Geometry *>(p); }
extern "C" void complete_geometry(void *p, int records, const int *rp,
                                  const int *rv, const int *wp, const int *wv,
                                  int *words, int *length, int *changes,
                                  int maxdelta) {
  auto *g = static_cast<Geometry *>(p);
  for (int i = 0; i < records; i++) {
    int nr = rp[i + 1] - rp[i], nw = wp[i + 1] - wp[i];
    if (nw >= 500) {
      length[i] = -1;
      continue;
    }
    length[i] = g->finish(rv + rp[i], nr, wv + wp[i], nw, words + 512 * i,
                          changes + i, maxdelta);
  }
}
extern "C" void check_words(int batch, int m, const uint8_t *syndromes,
                            const int *lengths, const int *words, const int *hp,
                            const int *hi, const float *weight,
                            const uint64_t *log, const int *rptr,
                            const int *regions, const float *scores,
                            const uint8_t *meters, const float *mean,
                            const float *sd, uint64_t *pred, float *cost,
                            float *peak, int *count, int *valid) {
  vector<uint8_t> test(m);
  for (int b = 0; b < batch; b++) {
    int n = lengths[b];
    if (n < 0)
      continue;
    float bins[9] = {};
    int met[9] = {};
    std::copy_n(syndromes + (long long)b * m, m, test.begin());
    for (int j = 0; j < n; j++) {
      int v = words[b * 512 + j];
      pred[b] ^= log[v];
      cost[b] += weight[v];
      for (int e = hp[v]; e < hp[v + 1]; e++)
        test[hi[e]] ^= 1;
      for (int e = rptr[v]; e < rptr[v + 1]; e++) {
        bins[regions[e]] += scores[e];
        met[regions[e]] += meters[v];
      }
    }
    for (int i = 0; i < 9; i++) {
      peak[b] = std::max(peak[b], (bins[i] - mean[i]) / sd[i]);
      count[b] = std::max(count[b], met[i]);
    }
    valid[b] = std::find(test.begin(), test.end(), 1) == test.end();
  }
}

extern "C" void fixed_geometry(void *model, int batch, int *base, const int *nw,
                               const int *residual, const int *nr, int *words,
                               int *lengths, int *changes, int maxdelta,
                               int threads) {
  auto *g = static_cast<Geometry *>(model);
  std::atomic<int> next(0);
  vector<std::thread> workers;
  for (int k = 0; k < std::min(threads, batch); k++)
    workers.emplace_back([&] {
      for (int i; (i = next++) < batch;) {
        if (nw[i] >= 500 || nr[i] > 160) {
          lengths[i] = -1;
          continue;
        }
        int *w = base + 512 * i;
        std::sort(w, w + nw[i]);
        lengths[i] = g->finish(residual + 161 * i, nr[i], w, nw[i],
                               words + 512 * i, changes + i, maxdelta);
      }
    });
  for (auto &w : workers)
    w.join();
}
extern "C" int readout_word(const void *model, const uint8_t *packed,
                            int *output) {
  const auto *g = static_cast<const Geometry *>(model);
  vector<uint8_t> bits(g->ns);
  for (int i = 0; i < g->ns; i++)
    bits[i] = (packed[i >> 3] >> (i & 7)) & 1;
  g->optimize(bits);
  int size = 0;
  for (int i = 0; i < g->ns; i++)
    if (bits[i])
      output[size++] = g->sel[i];
  return size;
}

// The two logical parity sectors share the other readout variables. Minimizing
// each sector gives an exact conditional channel-cost difference.
extern "C" void logical_margins(const void *model, int B, const int *lens,
                                const int *words, float *margins, int threads) {
  auto *g = static_cast<const Geometry *>(model);
  std::atomic<int> next(0);
  vector<std::thread> workers;
  for (int z = 0; z < std::min(threads, B); z++)
    workers.emplace_back([&] {
      vector<float> dc;
      for (int i; (i = next++) < B;) {
        if (lens[i] < 0) {
          margins[i] = -1;
          continue;
        }
        dc = g->groupweight;
        for (int j = 0; j < lens[i]; j++) {
          int v = words[i * 512 + j], b = g->inverse[v];
          if (b >= 0 && g->which[b] >= 0)
            dc[g->which[b]] -= 2 * g->w[v];
        }
        int gm = 0, lm = 0;
        float smallest = 1e5f;
        for (unsigned c = 0; c < g->comp.size(); c += 2) {
          int dim = g->comp[c], ex = g->comp[c + 1], half = 1 << ex,
              states = 2 * half;
          float dp[512], tmp[512];
          std::fill(dp, dp + states, 1e7f);
          dp[0] = 0;
          for (int d = 0; d < dim; d++) {
            int x = g->logical_link[lm + d];
            for (int j = 0; j < states; j++)
              tmp[j] = std::min(dp[j], dp[j ^ x] + dc[gm + d]);
            std::copy_n(tmp, states, dp);
          }
          float even = 1e7f, odd = 1e7f;
          for (int j = 0; j < states; j++) {
            float cost = dp[j];
            for (int e = 0; e < ex; e++)
              if (j >> e & 1)
                cost += dc[gm + dim + e];
            if (j < half)
              even = std::min(even, cost);
            else
              odd = std::min(odd, cost);
          }
          smallest = std::min(smallest, odd - even);
          gm += dim + ex;
          lm += dim;
        }
        margins[i] = smallest;
      }
    });
  for (auto &t : workers)
    t.join();
}
#endif

#ifdef UNIT_regional
// regional
#include <cstdint>

extern "C" void regional_scores(const int32_t* words, const int32_t* lengths,
                                const float* weights, int rows, int stride,
                                int columns, double* output) {
    for (int row = 0; row < rows; ++row) {
        double sum = 0;
        int length = lengths[row];
        if (length < 0 || length > stride) { output[row] = -1; continue; }
        for (int j = 0; j < length; ++j) {
            int index = words[row * stride + j];
            if (index < 0 || index >= columns) { sum = -1; break; }
            sum += weights[index];
        }
        output[row] = sum;
    }
}
#endif
