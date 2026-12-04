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

#ifdef UNIT_count_orbit_screen
// count orbit screen
// Compare the two surgery parities over every readout gauge and one circuit-null data direction.
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <limits>
#include <vector>

extern "C" void count_orbits(int n, int width, int ncols, const int* select,
        const int* ptr, const int* columns, const int* home, const int* group,
        const double* weights, const double* base, const int* transition,
        const int* regional_ptr, const int* direction_ptr, const int* direction,
        const uint64_t* effects, const int* minimum, int* high, int* referral,
        int* best_move, uint32_t* best_gauge, double* best_cost) {
    std::vector<int> seen(ncols,-1);
    for (int i=0; i<n; ++i) {
        const int row=select[i];
        std::array<int,9> counts{};
        int total=0;
        for (int a=ptr[row]; a<ptr[row+1]; ++a) {
            int c=columns[a];
            seen[c]=i;
            if(home[c]>=0) {++counts[home[c]]; ++total;}
        }
        for(int k=0; k<9; ++k) {
            if(counts[k]<10 || (counts[k]<16 && counts[k]<minimum[k*width+std::min(total,width-1)])) continue;
            high[i]|=1<<k;
            std::array<double,30> signed_groups;
            std::copy_n(base+30*k,30,signed_groups.begin());
            for(int a=ptr[row];a<ptr[row+1];++a) {
                int col=columns[a], g=group[col]-30*k;
                if(g>=0 && g<30)signed_groups[g]-=2*weights[col];
            }
            int output=(9*i+k)*2;
            for(int j=regional_ptr[k]-1; j<regional_ptr[k+1]; ++j) {
                bool identity=j==regional_ptr[k]-1;
                auto terms=signed_groups;
                double fixed=0.;
                uint64_t effect=identity?0:effects[j];
                if(!identity)for(int a=direction_ptr[j];a<direction_ptr[j+1];++a) {
                    int col=direction[a],g=group[col]-30*k;
                    double change=(seen[col]==i?-1:1)*weights[col];
                    fixed+=change;
                    if(g>=0 && g<30)terms[g]-=2*change;
                }
                // A readout group with given XOR signature is interchangeable with
                // every other group of that signature. Its unconstrained minimum
                // takes all negative terms. To change parity flip its cheapest term.
                std::array<double,8> flip;
                std::array<uint32_t,8> cheapest{};
                flip.fill(std::numeric_limits<double>::infinity());
                uint32_t baseline=0;
                int state=0;
                for(int t=0;t<28;++t) {
                    int code=transition[28*k+t];
                    if(terms[t]<0) {fixed+=terms[t];baseline|=1u<<t;state^=code;}
                    if(std::abs(terms[t])<flip[code]) {
                        flip[code]=std::abs(terms[t]);cheapest[code]=1u<<t;
                    }
                }
                std::array<double,8> costs;
                std::array<uint32_t,8> gauges{};
                costs.fill(std::numeric_limits<double>::infinity());
                costs[state]=fixed;gauges[state]=baseline;
                for(int t=1;t<8;++t)if(std::isfinite(flip[t])) {
                    auto prev=costs;auto masks=gauges;
                    for(int q=0;q<8;++q)if(prev[q^t]+flip[t]<costs[q]) {
                        costs[q]=prev[q^t]+flip[t];gauges[q]=masks[q^t]^cheapest[t];
                    }
                }
                for(int q=0;q<8;++q) {
                    uint64_t effect_total=effect^((q&4)?(uint64_t(1)<<k):0);
                    int slot=output+(effect_total!=0);
                    double v=costs[q]+((q&1)?terms[28]:0.)+((q&2)?terms[29]:0.);
                    if(v<best_cost[slot]) {
                        best_cost[slot]=v;best_move[slot]=identity?-1:j;
                        best_gauge[slot]=gauges[q]|(uint32_t(q&3)<<28);
                    }
                }
            }
            if(best_cost[output+1]<=best_cost[output]+1e-7)referral[i]|=1<<k;
        }
    }
}
#endif

#ifdef UNIT_fast_count_region_kernel
// fast count region kernel
// A batched, conditional regional candidate search for the measured X observable.
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <limits>
#include <numeric>
#include <random>
#include <vector>

extern "C" int serial_bp(int,int,const int*,const int*,const uint8_t*,const float*,const int*,const int*,const short*,int,int,int,float*,uint8_t*);
extern "C" int osd(int,int,const int*,const int*,const uint8_t*,const int*,const uint8_t*,const float*,int,uint8_t*);

struct Window {
    int n,m;
    const int *columns,*global_to_local,*cp,*ri,*rp,*ci,*membership,*group_ptr,*group_col,*trans,*lut;
    const short *inverse;
    const float *weights,*baseline;
    const double *twocheck,*group_base;
    const uint8_t *meter,*logical;
};

extern "C" void* count_create(int n,int m,const int *columns,const int *global_to_local,const int *cp,const int *ri,
    const int *rp,const int *ci,const int *membership,const int *group_ptr,const int *group_col,const int *trans,
    const int *lut,const short *inverse,const float *weights,const float *baseline,const double *twocheck,
    const double *group_base,const uint8_t *meter,const uint8_t *logical) {
    return new Window{n,m,columns,global_to_local,cp,ri,rp,ci,membership,group_ptr,group_col,trans,lut,
                      inverse,weights,baseline,twocheck,group_base,meter,logical};
}
extern "C" void count_free(void *p) { delete static_cast<Window*>(p); }

static uint32_t opposite_groups(const Window& g, const std::vector<int>& inside) {
    double weights[30];std::copy_n(g.group_base,30,weights);
    for(int c:inside) if(g.membership[c]>=0) weights[g.membership[c]]-=2.*g.weights[c];
    const double inf=std::numeric_limits<double>::infinity();
    std::array<double,8> cost={0,inf,inf,inf,inf,inf,inf,inf}, next;
    std::array<uint32_t,8> flags={}, changed;
    for(int j=0;j<28;++j) {
        for(int s=0;s<8;++s) {
            int prior=s^g.trans[j];double alternative=cost[prior]+weights[j];
            if(alternative<cost[s]) {next[s]=alternative;changed[s]=flags[prior]|(uint32_t(1)<<j);}
            else {next[s]=cost[s];changed[s]=flags[s];}
        }
        cost=next;flags=changed;
    }
    int best=4;double minimum=inf;
    for(int s=4;s<8;++s) {
        double value=cost[s]+(s&1)*weights[28]+((s>>1)&1)*weights[29];
        if(value<minimum) {minimum=value;best=s;}
    }
    return flags[best]|(uint32_t(best&3)<<28);
}

extern "C" int count_batch(void *ptr,int shots,const int *sp,const int *sources,int width,int extra_meters,
    float factor,int steps,int split,int damp,int extras,int seed,const int *order_table,int order_limit,
    double *gaps,int *answer_ptr,int *answers,int answer_capacity) {
    const Window& g=*static_cast<Window*>(ptr);
    std::vector<double> score(g.n);
    std::vector<int> rank(g.n),inside,candidates,seen(g.m+1),active,rec(g.m+1,-1),midx;
    std::vector<uint8_t> target(g.m);
    int cursor=0;
    for(int i=0;i<shots;++i) {
        inside.clear();active.clear();candidates.clear();midx.clear();
        std::fill(target.begin(),target.end(),0);
        int bit=1;double original_cost=0;
        for(int k=sp[i];k<sp[i+1];++k) {
            int c=g.global_to_local[sources[k]];
            if(c<0) continue;
            inside.push_back(c);bit^=g.logical[c];original_cost+=g.weights[c];
            for(int e=g.cp[c];e<g.cp[c+1];++e)target[g.ri[e]]^=1;
        }
        std::copy_n(g.baseline,g.n,score.begin());
        for(int r=0;r<g.m;++r) if(target[r]) {
            double q=g.twocheck[r];
            for(int e=g.rp[r];e<g.rp[r+1];++e)score[g.ci[e]]-=q;
        }
        std::iota(rank.begin(),rank.end(),0);
        auto less=[&](int a,int b){return score[a]<score[b] || (score[a]==score[b] && a<b);};
        int take=std::min(width,g.n);
        if(take<g.n)std::nth_element(rank.begin(),rank.begin()+take,rank.end(),less);
        candidates.assign(rank.begin(),rank.begin()+take);
        candidates.insert(candidates.end(),inside.begin(),inside.end());
        auto flags=opposite_groups(g,inside);
        while(flags) {
            int group=__builtin_ctz(flags);flags&=flags-1;
            candidates.insert(candidates.end(),g.group_col+g.group_ptr[group],g.group_col+g.group_ptr[group+1]);
        }
        if(extra_meters!=0) {
            for(int c=0;c<g.n;++c)if(g.meter[c])midx.push_back(c);
            int q=extra_meters<0?int(midx.size()):std::min(extra_meters,int(midx.size()));
            if(q<int(midx.size()))std::nth_element(midx.begin(),midx.begin()+q,midx.end(),less);
            candidates.insert(candidates.end(),midx.begin(),midx.begin()+q);
        }
        std::sort(candidates.begin(),candidates.end());
        candidates.erase(std::unique(candidates.begin(),candidates.end()),candidates.end());
        int n=candidates.size();
        std::fill(seen.begin(),seen.end(),0);
        for(int c:candidates) {
            for(int e=g.cp[c];e<g.cp[c+1];++e){int r=g.ri[e];if(!seen[r]++)active.push_back(r);}
            if(g.logical[c] && !seen[g.m]++)active.push_back(g.m);
        }
        if(!seen[g.m])return -1;
        std::sort(active.begin(),active.end());
        int m=active.size();std::vector<int> rp(m+1,0),cp(n+1,0),ri,order(m),rpos(m);
        std::vector<uint8_t> syndrome(m),hard(n),out(n);
        std::vector<float> w(n),soft(n);
        for(int r=0;r<m;r++){int old=active[r];rec[old]=r;rp[r+1]=rp[r]+seen[old];syndrome[r]=(old==g.m?bit:target[old]);}
        std::copy_n(rp.begin(),m,rpos.begin());
        std::vector<int> ci(rp.back());ri.reserve(rp.back());
        for(int j=0;j<n;j++) {
            int c=candidates[j];w[j]=g.weights[c]*(g.meter[c]?factor:1.f);
            for(int e=g.cp[c];e<g.cp[c+1];++e){int r=rec[g.ri[e]];ri.push_back(r);ci[rpos[r]++]=j;}
            if(g.logical[c]){int r=rec[g.m];ri.push_back(r);ci[rpos[r]++]=j;}
            cp[j+1]=ri.size();
        }
        if(seed && m<=order_limit)std::copy_n(order_table+m*(m-1)/2,m,order.begin());
        else {std::iota(order.begin(),order.end(),0);if(seed){std::mt19937 rng(seed);std::shuffle(order.begin(),order.end(),rng);}}
        int residual=serial_bp(m,n,rp.data(),ci.data(),syndrome.data(),w.data(),order.data(),g.lut,g.inverse,
                              steps,split,damp,soft.data(),hard.data());
        bool valid=true;
        if(residual) {
            std::iota(rank.begin(),rank.begin()+n,0);
            auto by_confidence=[&](int a,int b){auto x=std::abs(soft[a]),y=std::abs(soft[b]);return x<y || (x==y&&a<b);};
            std::sort(rank.begin(),rank.begin()+n,by_confidence);
            valid=osd(m,n,cp.data(),ri.data(),syndrome.data(),rank.data(),hard.data(),w.data(),extras,out.data())!=0;
        }else out=hard;
        gaps[i]=std::numeric_limits<double>::infinity();answer_ptr[i]=cursor;
        if(!valid)continue;
        double cost=0.;std::vector<uint8_t> check(m);
        for(int j=0;j<n;++j) if(out[j]) {
            int c=candidates[j];cost+=g.weights[c];
            if(cursor>=answer_capacity)return -2;
            answers[cursor++]=g.columns[c];
            for(int e=cp[j];e<cp[j+1];++e)check[ri[e]]^=1;
        }
        if(check!=syndrome)return -3;
        gaps[i]=cost-original_cost;
    }
    answer_ptr[shots]=cursor;
    return 0;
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

#ifdef UNIT_native_alias_screen
// native alias screen
#include <algorithm>
#include <cstdint>
#include <vector>

struct Group {
    int epoch=-1, count=0, keep_column=-1, keep_weight=0;
    uint64_t mask=0, word=0, keep_mask=0, keep_word=0;
};
struct PathState {
    int epoch=-1, count=0;
    uint64_t mask=0, word=0;
};

extern "C" void native_alias_screen(int shots,int num_paths,int num_groups,const int* ptr,
    const int* columns,const int* ev_ptr,const int* ev_group,const uint64_t* ev_mask,const uint64_t* ev_word,
    const int* group_path,const uint8_t* zero,const int* null_ptr,const uint64_t* null_mask,
    const uint64_t* null_word,int* margins,int* paths) {
    std::vector<Group> groups(num_groups);
    std::vector<PathState> states(num_paths);
    std::vector<int> used_groups,used_paths;
    for(int i=0;i<shots;++i){
        used_groups.clear();used_paths.clear();
        auto add=[&](int j,uint64_t mask,uint64_t word,int count){
            auto& s=states[j];
            if(s.epoch!=i){s=PathState();s.epoch=i;used_paths.push_back(j);}
            s.mask^=mask;s.word^=word;s.count+=count;
        };
        for(int a=ptr[i];a<ptr[i+1];++a){
            int c=columns[a];
            for(int k=ev_ptr[c];k<ev_ptr[c+1];++k){
                int id=ev_group[k];uint64_t m=ev_mask[k],ew=ev_word[k];
                if(zero[id]){add(group_path[id],m,ew,1);continue;}
                auto& g=groups[id];
                if(g.epoch!=i){g=Group();g.epoch=i;}
                g.mask^=m;g.word^=ew;++g.count;
                if(g.count==2)used_groups.push_back(id);
                int w=__builtin_popcountll(m);
                if(g.keep_column<0 || w<g.keep_weight || (w==g.keep_weight && c<g.keep_column)){
                    g.keep_mask=m;g.keep_column=c;g.keep_weight=w;g.keep_word=ew;
                }
            }
        }
        for(int id:used_groups){
            auto& g=groups[id];
            bool keep=g.count&1;
            add(group_path[id],g.mask^(keep?g.keep_mask:0),g.word^(keep?g.keep_word:0),g.count-keep);
        }
        int best=1000,best_other=1000,best_same=1000,best_removed=1000,best_path=-1;
        for(int j:used_paths){
            const auto& s=states[j];int same=1000,other=1000;
            for(int a=null_ptr[j];a<null_ptr[j+1];++a){
                int n=__builtin_popcountll(s.mask^null_mask[a]);
                if(s.word!=null_word[a])other=std::min(other,n);else same=std::min(same,n);
            }
            if(same==1000)same=s.count;
            int diff=other-same;
            if(diff<best || (diff==best && (other<best_other || (other==best_other &&
               (same<best_same || (same==best_same && (s.count<best_removed ||
                (s.count==best_removed && j<best_path)))))))){
                best=diff;best_other=other;best_same=same;best_removed=s.count;best_path=j;
            }
        }
        margins[i]=best;paths[i]=best_path;
    }
}
#endif

#ifdef UNIT_native_location_mass
// native location mass
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <limits>
#include <unordered_map>
#include <utility>
#include <vector>

using Mask = std::uint64_t;
using Real = long double;
using Polynomial = std::unordered_map<Mask, Real>;
struct Factor {
    Mask scope;
    Polynomial terms;
};

static Real exact_component(int n, const std::vector<Factor> &factors) {
    if (n <= 14) {
        std::vector<Real> coefficients(Mask{1} << n, 0);
        coefficients[0] = 1;
        for (const Factor &f : factors) {
            // Nonempty monomials strictly increase the mask. Descending order
            // makes each physical location available at most once.
            for (std::size_t u=coefficients.size(); u-- > 0;) {
                if (!coefficients[u]) continue;
                for (const auto &[term, value] : f.terms) {
                    if (term && !(u & term)) coefficients[u | term] += coefficients[u] * value;
                }
            }
        }
        return coefficients.back();
    }
    std::vector<Factor> parts(factors);
    Mask remaining = (Mask{1} << n) - 1;
    Real scalar = 1;
    while (remaining) {
        Mask pivot=0;
        unsigned best_width=1000, best_count=1000;
        for (Mask todo=remaining; todo; todo &= todo-1) {
            Mask bit=todo & -todo, scope=0;
            unsigned count=0;
            for (const auto &f : parts) {
                if (f.scope & bit) { scope |= f.scope; ++count; }
            }
            if (!count) return 0;
            unsigned width=__builtin_popcountll(scope);
            if (std::make_pair(width,count)<std::make_pair(best_width,best_count)) {
                best_width=width; best_count=count; pivot=bit;
            }
        }
        std::vector<Factor> outside, bucket;
        for (auto &f : parts) {
            if (f.scope & pivot) bucket.push_back(std::move(f));
            else outside.push_back(std::move(f));
        }
        std::stable_sort(bucket.begin(),bucket.end(),[](const Factor &a,const Factor &b) {
            return a.terms.size()<b.terms.size();
        });
        Polynomial work{{0,1}};
        Mask scope=0;
        for (std::size_t i=0;i<bucket.size();++i) {
            const Factor &f=bucket[i];
            scope |= f.scope;
            Polynomial current;
            bool last=i+1==bucket.size();
            for (const auto &[a,x] : work) for (const auto &[b,y] : f.terms) {
                if (a & b) continue;
                Mask joined=a | b;
                if (last && !(joined & pivot)) continue;
                current[last ? (joined ^ pivot) : joined] += x*y;
            }
            if (current.empty()) return 0;
            if (current.size()>250000) return std::numeric_limits<Real>::quiet_NaN();
            work=std::move(current);
        }
        if (work.size()==1 && work.count(0)) scalar *= work.at(0);
        else outside.push_back({scope ^ pivot,std::move(work)});
        parts=std::move(outside);
        remaining ^= pivot;
    }
    return scalar;
}

struct Disjoint {
    std::vector<int> parent;
    explicit Disjoint(int n):parent(n) { for (int i=0;i<n;++i) parent[i]=i; }
    int root(int i) {
        while (parent[i]!=i) { parent[i]=parent[parent[i]]; i=parent[i]; }
        return i;
    }
    void join(int a,int b) { parent[root(b)]=root(a); }
};

extern "C" double location_log_mass(
    int nx,const int *x,int nz,const int *z,int ne,const int *excluded,
    const int *main_ptr,const int *by_main,const int *other_ptr,const int *by_other,
    const int *opposite,const int *location,const double *odds,int *maximum) {
    const int total=nx+nz;
    Disjoint sets(total);
    using Coverage = std::pair<int,int>;
    std::unordered_map<int,std::vector<Coverage>> sites;
    auto add=[&](int idx,int a,int b) {
        int loc=location[idx];
        if (ne && std::binary_search(excluded,excluded+ne,loc)) return;
        auto &possible=sites[loc];
        if (!possible.empty()) sets.join(possible.front().first,a);
        if (b>=0) sets.join(a,b);
        possible.emplace_back(a,b);
    };
    for (int i=0;i<nx;++i) for (int k=main_ptr[x[i]];k<main_ptr[x[i]+1];++k) {
        int idx=by_main[k], g=opposite[idx];
        if (!g) add(idx,i,-1);
        else {
            const int *token=std::lower_bound(z,z+nz,g);
            if (token!=z+nz && *token==g) add(idx,i,nx+int(token-z));
        }
    }
    for (int j=0;j<nz;++j) for (int k=other_ptr[z[j]];k<other_ptr[z[j]+1];++k)
        add(by_other[k],nx+j,-1);
    std::vector<int> local(total),sizes(total,0);
    for (int i=0;i<total;++i) local[i]=sizes[sets.root(i)]++;
    std::vector<std::vector<Factor>> factors(total);
    std::vector<Polynomial> singleton(total);
    *maximum=0;
    for (int n : sizes) {
        *maximum=std::max(*maximum,n);
        if (n>=63) return std::numeric_limits<double>::quiet_NaN();
    }
    for (const auto &[loc,edges] : sites) {
        const int root=sets.root(edges.front().first);
        Polynomial terms;
        Mask scope=0;
        for (auto [a,b] : edges) {
            Mask term=Mask{1}<<local[a];
            if (b>=0) term |= Mask{1}<<local[b];
            terms[term]+=odds[loc];
            scope |= term;
        }
        if (terms.size()==1) singleton[root][scope]+=terms[scope];
        else { terms[0]=1; factors[root].push_back({scope,std::move(terms)}); }
    }
    Real answer=0;
    for (int r=0;r<total;++r) {
        int n=sizes[r];
        if (!n) continue;
        for (auto [mask,weight] : singleton[r]) factors[r].push_back({mask,{{0,1},{mask,weight}}});
        if (factors[r].empty()) return -std::numeric_limits<double>::infinity();
        Real value=exact_component(n,factors[r]);
        if (std::isnan(value)) return std::numeric_limits<double>::quiet_NaN();
        if (value<=0) return -std::numeric_limits<double>::infinity();
        answer+=std::log(value);
    }
    return double(answer);
}
#endif

#ifdef UNIT_native_paired
// native paired
// Positive coefficient of a product of physical-site factors. A branch can
// cover one compact token or a pair of tokens in opposite detector sectors.
#include <cstdint>
#include <vector>

extern "C" double native_pair_sum(int tokens, int sites, const int* start,
        const uint32_t* masks, const double* weights) {
    const uint32_t states = uint32_t(1) << tokens;
    std::vector<double> dp(states, 0.);
    dp[0] = 1.;
    for (int site = 0; site < sites; ++site) {
        for (uint32_t j = states; j-- > 0;) {
            const double before = dp[j];
            if (!before) continue;
            for (int q = start[site]; q < start[site + 1]; ++q) {
                const uint32_t term = masks[q];
                if (!(term & j)) dp[term | j] += before * weights[q];
            }
        }
    }
    return dp.back();
}
#endif

#ifdef UNIT_raw_readout_gate
// raw readout gate
// Screen a packed detector frame only when the proposed correction concentrates
// on readouts in the same physical surgery and circuit direction.
#include <array>
#include <cstddef>
#include <cstdint>
#include <vector>

extern "C" void raw_readout_gate(int shots, int directions, int stride,
    const uint8_t* detectors, const int* ptr, const int* columns,
    const int* home, const int* incidence_ptr, const int* incidence,
    const int* region, const int* rows_ptr, const int* rows, const float* weight,
    const float* intercept, float threshold, int* output) {
    std::vector<int> hits(directions),stamp(directions,-1),touched;
    for (int i=0;i<shots;++i) {
        std::array<int,9> counts{};
        touched.clear();
        for (int n=ptr[i];n<ptr[i+1];++n) {
            const int c=columns[n];
            if (home[c]>=0) ++counts[home[c]];
            for (int h=incidence_ptr[c];h<incidence_ptr[c+1];++h) {
                const int j=incidence[h];
                if (stamp[j]!=i) {stamp[j]=i;hits[j]=0;touched.push_back(j);}
                ++hits[j];
            }
        }
        int mask=0;
        const uint8_t* raw=detectors+static_cast<std::size_t>(i)*stride;
        for (int j:touched) {
            const int k=region[j];
            if (hits[j]<4 || counts[k]<10 || (mask&(1<<k))) continue;
            double sum=intercept[j];
            for (int n=rows_ptr[j];n<rows_ptr[j+1];++n) {
                const int r=rows[n];
                if ((raw[r>>3]>>(r&7))&1) sum+=weight[n];
            }
            if (sum>=threshold) mask|=1<<k;
        }
        output[i]=mask;
    }
}
#endif

#ifdef UNIT_readout_rivals
// readout rivals
// Select a region with concentrated proposed readout faults and a physically reachable rival class.
#include <algorithm>
#include <cstdint>
#include <vector>
extern "C" void competing_regions(int batch, int stride, const int *words, const int *length,
    const uint8_t *enabled, const uint16_t *readout_regions, const int *edge_ptr,
    const int *edge_id, const double *weights, int nd, const double *costs,
    const int *region, int *selected) {
  std::vector<double> change(nd);
  for (int i = 0; i < batch; ++i) {
    selected[i] = -1;
    if (!enabled[i] || length[i] <= 0) continue;
    std::copy_n(costs, nd, change.begin());
    int measurements[9] = {};
    for (int j = 0; j < length[i]; ++j) {
      int col = words[i * stride + j];
      unsigned mask = readout_regions[col];
      while (mask) {
        ++measurements[__builtin_ctz(mask)];
        mask &= mask - 1;
      }
      for (int z = edge_ptr[col]; z < edge_ptr[col + 1]; ++z)
        change[edge_id[z]] -= 2.0 * weights[col];
    }
    double best = 40.0;
    for (int k = 0; k < nd; ++k) {
      if (measurements[region[k]] >= 9 && change[k] <= best) {
        selected[i] = region[k];
        best = change[k];
      }
    }
  }
}
#endif

#ifdef UNIT_regional_risk
// regional risk
// Conservative batch screen on accepted compact corrections. Read only circuit
// incidence, local counts, and native priors. Detailed referral uses the same
// witness and independently checks each physical competitor.
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <limits>
#include <vector>

extern "C" void regional_risk(int shots,int n_moves,int count_width,double cost_cutoff,const int* support_ptr,const int* columns,
        const uint8_t* tier,const int* inverted_ptr,const int* inverted,const double* weight,
        const uint8_t* meter,const int* home,const int* data_cut,const int* group,
        const int* move_region,const double* total,const double* radius,const double* data_sum,
        const double* data_radius,const double* base_group,const int* transitions,
        const double* readout_limit,const double* mixed_limit,const int* readout_minimum,
        const int* cut_minimum,const int* late_minimum,const int* physical_minimum,
        const int* window_membership,const double* retention_limits,int* output) {
    std::vector<int> stamp(n_moves,-1),touched,active(n_moves);
    std::vector<double> overlap(n_moves),data_overlap(n_moves);
    std::vector<int> always;
    constexpr double eps=0.0001;
    for(int j=0;j<n_moves;++j)if(total[j]<=radius[j]+eps)always.push_back(j);
    for(int i=0;i<shots;++i) {
        std::array<int,9> counts{},cut{},candidate{};
        double support_cost=0.;
        touched.clear();
        auto begin=[&](int j) {
            if(stamp[j]!=i) {
                stamp[j]=i;touched.push_back(j);
                active[j]=0;overlap[j]=data_overlap[j]=0.;
            }
        };
        for(int j:always)begin(j);
        for(int p=support_ptr[i];p<support_ptr[i+1];++p) {
            const int c=columns[p];
            if(home[c]>=0)++counts[home[c]];
            if(data_cut[c]>=0)++cut[data_cut[c]];
            support_cost+=weight[c];
            for(int a=inverted_ptr[c];a<inverted_ptr[c+1];++a) {
                int j=inverted[a];begin(j);overlap[j]+=weight[c];
                if(!meter[c]){++active[j];data_overlap[j]+=weight[c];}
            }
        }
        int flags=0;
        for(int j:touched) {
            int k=move_region[j];
            if(total[j]-2*overlap[j]<=radius[j]+eps)flags|=1<<k;
            if(active[j]>=2 && data_sum[j]-2*data_overlap[j]<=data_radius[j]+eps)candidate[k]=1;
        }
        int total_meter=0;
        for(int n:counts)total_meter+=n;
        total_meter=std::min(total_meter,count_width-1);
        for(int k=0;k<9;++k) {
            const bool high=counts[k]>=10 && (counts[k]>=16 || counts[k]>=readout_minimum[k*count_width+total_meter]);
            if(high)flags|=1<<(10+k);
            if((tier[i]==0 || tier[i]>=3) && counts[k]>=10 &&
                     (counts[k]>=16 || counts[k]>=late_minimum[k*count_width+total_meter])) flags|=1<<(19+k);
            if((tier[i]==0 || tier[i]>=4) && counts[k]>=10 &&
                     (counts[k]>=16 || counts[k]>=physical_minimum[k*count_width+total_meter])) flags|=1<<9;
            if(cut[k]>=cut_minimum[k] || (high && support_cost>=cost_cutoff))flags|=1<<9;
            if(cut[k]>=5 || counts[k]>=16 || (counts[k]>=12 && (tier[i]==0 || tier[i]==6)))flags|=1<<k;
            if((flags&(1<<k)) || (!candidate[k] && counts[k]<8))continue;
            std::array<double,30> signed_group;
            std::copy_n(base_group+30*k,30,signed_group.begin());
            for(int p=support_ptr[i];p<support_ptr[i+1];++p) {
                const int c=columns[p],j=group[c]-30*k;
                if(j>=0 && j<30)signed_group[j]-=2*weight[c];
            }
            std::array<double,8> dp;
            dp.fill(1.e20);dp[0]=0.;
            for(int j=0;j<28;++j) {
                auto previous=dp;int target=transitions[28*k+j];
                for(int q=0;q<8;++q)dp[q]=std::min(previous[q],previous[q^target]+signed_group[j]);
            }
            for(int q=0;q<8;++q) {
                if(q&1)dp[q]+=signed_group[28];
                if(q&2)dp[q]+=signed_group[29];
            }
            double gap=*std::min_element(dp.begin()+4,dp.end())-*std::min_element(dp.begin(),dp.begin()+4);
            if((candidate[k]&&gap<=mixed_limit[k]+eps)||(counts[k]>=8&&gap<=readout_limit[k]+eps))flags|=1<<k;
        }
        // Early-tier records otherwise leave memory. Retain only high-cost
        // windows for the subsequent complementary-detector activity test.
        if(tier[i]>0 && tier[i]<4) {
            int eligible=0;
            for(int k=0;k<9;++k)if(counts[k]>=8)eligible|=1<<k;
            if(eligible) {
                std::array<double,9> regional_cost{};
                for(int j=support_ptr[i];j<support_ptr[i+1];++j) {
                    int c=columns[j];
                    for(int bits=window_membership[c]&eligible;bits;bits&=bits-1)
                        regional_cost[__builtin_ctz(static_cast<unsigned>(bits))]+=static_cast<float>(weight[c]);
                }
                for(int k=0;k<9;++k)
                    if((eligible&(1<<k))&&regional_cost[k]+eps>=retention_limits[k])flags|=1<<28;
            }
        }
        output[i]=flags;
    }
}
#endif

#ifdef UNIT_sector_sum
// sector sum
// Sum both logical-sector probabilities over a bounded data space and all readout degeneracies.
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <limits>
#include <vector>

namespace {
double log_add(double a,double b) {
    if (a<b) std::swap(a,b);
    if (!std::isfinite(b) || a-b>40.) return a;
    return a+std::log1p(std::exp(b-a));
}
struct Values { double mass[2], cost[2]; };
Values component(const double *groups,const int *move) {
    constexpr double inf=std::numeric_limits<double>::infinity();
    double mass[8]={0.,-inf,-inf,-inf,-inf,-inf,-inf,-inf};
    double cost[8]={0.,inf,inf,inf,inf,inf,inf,inf};
    for (int j=0;j<28;++j) {
        // The transition is an involution. Each pair can be updated in place.
        const int mask=move[j];
        for (int a=0;a<8;++a) {
            const int b=a^mask;
            if (a>b) continue;
            const double ma=mass[a],mb=mass[b],ca=cost[a],cb=cost[b],v=groups[j];
            mass[a]=log_add(ma,mb-v); cost[a]=std::min(ca,cb+v);
            if (a!=b) {mass[b]=log_add(mb,ma-v);cost[b]=std::min(cb,ca+v);}
        }
    }
    Values out{{-inf,-inf},{inf,inf}};
    for (int i=0;i<8;++i) {
        const double v=((i&1)?groups[28]:0.)+((i&2)?groups[29]:0.);
        out.mass[i>>2]=log_add(out.mass[i>>2],mass[i]-v);
        out.cost[i>>2]=std::min(out.cost[i>>2],cost[i]+v);
    }
    return out;
}
}
extern "C" void sum_sectors(int n,int dimension,int region,double raw,const int *ptr,const int *cols,
    const uint64_t *effects,const double *initial,const int *membership,const double *baseline,
    const int *moves,double *result,uint32_t *choices) {
    constexpr double inf=std::numeric_limits<double>::infinity();
    std::vector<double> signed_weights(initial,initial+n),groups(baseline,baseline+270);
    std::array<bool,9> active{};
    for(int c=0;c<n;++c) if(membership[c]>=0)active[membership[c]/30]=true;
    Values fixed[9];
    for(int k=0;k<9;++k)fixed[k]=component(groups.data()+30*k,moves+28*k);
    uint64_t logical=0;
    result[0]=result[1]=-inf; result[2]=result[3]=inf;
    choices[0]=choices[1]=0;
    const uint32_t end=uint32_t(1)<<dimension;
    for(uint32_t index=0;index<end;++index) {
        if(index) {
            const int j=__builtin_ctz(index);
            logical^=effects[j];
            for(int p=ptr[j];p<ptr[j+1];++p) {
                const int c=cols[p],g=membership[c];const double v=signed_weights[c];
                raw+=v; if(g>=0)groups[g]-=2.*v; signed_weights[c]=-v;
            }
        }
        if(logical>>9) continue;
        double lp[2]={-raw,-raw},cost[2]={raw,raw};
        for(int k=0;k<9;++k) {
            const Values v=active[k]?component(groups.data()+30*k,moves+28*k):fixed[k];
            const int bit=(logical>>k)&1;
            for(int s=0;s<2;++s) {
                const int b=bit^(s && k==region);
                lp[s]+=v.mass[b];cost[s]+=v.cost[b];
            }
        }
        for(int s=0;s<2;++s) {
            result[s]=log_add(result[s],lp[s]);
            if(cost[s]<result[2+s]){result[2+s]=cost[s];choices[s]=index^(index>>1);}
        }
    }
}

// Inspect every accepted physical correction. The count includes readouts
// fixed by the syndrome as well as those in the readout null space.
extern "C" void check_readout_counts(int n, int stride, const int* words,
        const int* lengths, const uint8_t* eligible, const uint16_t* regions,
        const int* group, const double* weights, const double* base,
        const int* group_size, const int* transitions, int* elevated, int* deeper, int* weak) {
    const double strong = std::log(1000.0), tilt = std::log(2.0);
    for (int i = 0; i < n; ++i) {
        elevated[i] = deeper[i] = weak[i] = 0;
        if (!eligible[i] || lengths[i] <= 0) continue;
        const int* w = words + i * stride;
        int counts[9] = {};
        for (int j = 0; j < lengths[i]; ++j) {
            unsigned m = regions[w[j]];
            while (m) { ++counts[__builtin_ctz(m)]; m &= m - 1; }
        }
        for (int k = 0; k < 9; ++k) {
            if (counts[k] < 12) continue;
            elevated[i] |= 1 << k;
            if (counts[k] >= 16) deeper[i] |= 1 << k;
            double costs[30], tilted[30];
            int offset = 30 * k;
            for (int a = 0; a < 30; ++a) {
                costs[a] = base[offset + a];
                tilted[a] = costs[a] + tilt * group_size[offset + a];
            }
            for (int j = 0; j < lengths[i]; ++j) {
                int c = w[j], a = group[c] - offset;
                if (a >= 0 && a < 30) {
                    costs[a] -= 2.0 * weights[c];
                    tilted[a] -= 2.0 * (weights[c] + tilt);
                }
            }
            const auto natural = component(costs, transitions + 28 * k);
            const auto adverse = component(tilted, transitions + 28 * k);
            if (natural.mass[0] - natural.mass[1] < strong ||
                adverse.mass[0] - adverse.mass[1] < strong) {
                weak[i] |= 1 << k;
                deeper[i] |= 1 << k;
            }
        }
    }
}

// Compare one complete word with the sum of every different word. The
// generators are independent on their data columns and detector-null on the
// original graph. Each distinct data assignment is therefore counted once.
extern "C" void word_against_rest(int n, int dimension, double raw,
        const int* ptr, const int* indices, const uint64_t* effects,
        const double* initial, const int* membership, const double* baseline,
        const int* moves, double* result) {
    const double inf = std::numeric_limits<double>::infinity();
    std::vector<double> sign(initial, initial + n), groups(baseline, baseline + 270);
    std::array<bool,9> active{};
    Values fixed[9];
    for (int i = 0; i < n; ++i)
        if (membership[i] >= 0) active[membership[i] / 30] = true;
    for (int k = 0; k < 9; ++k) fixed[k] = component(groups.data()+30*k, moves+28*k);
    uint64_t delta = 0;
    result[0] = result[1] = -inf;
    for (uint32_t assignment = 0; assignment < (uint32_t(1) << dimension); ++assignment) {
        if (assignment) {
            int j = __builtin_ctz(assignment);
            delta ^= effects[j];
            for (int t = ptr[j]; t < ptr[j+1]; ++t) {
                int c = indices[t], g = membership[c];
                double v = sign[c];
                raw += v;
                if (g >= 0) groups[g] -= 2.0 * v;
                sign[c] = -v;
            }
        }
        double same = (delta >> 9) ? -inf : -raw;
        double other = (delta >> 9) ? -raw : -inf;
        for (int k = 0; k < 9; ++k) {
            const auto v = active[k] ? component(groups.data()+30*k, moves+28*k) : fixed[k];
            int bit = (delta >> k) & 1;
            other = log_add(other + log_add(v.mass[0],v.mass[1]), same + v.mass[bit ^ 1]);
            same += v.mass[bit];
        }
        result[0] = log_add(result[0],same);
        result[1] = log_add(result[1],other);
    }
}
#endif

#ifdef UNIT_window_bp
// window bp
// Deterministic check-layered min-sum for a conditional circuit subgraph.
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <limits>
#include <numeric>
#include <random>
#include <vector>

extern "C" int window_bp(int rows, int columns, const int* ptr, const int* ids,
        const uint8_t* target, const double* prior, int iterations, double scale,
        double damping, int schedule, unsigned seed, double jitter,
        double* best, double* final) {
    std::mt19937 rng(seed);
    auto shuffle = [&](std::vector<int>& values) {
        for (size_t j = values.size(); j > 1; --j) {
            const uint64_t cut = uint64_t(1) << 32;
            uint64_t draw;
            do { draw = rng(); } while (draw >= cut - cut % j);
            std::swap(values[j - 1], values[draw % j]);
        }
    };
    std::vector<double> belief(columns), messages(ptr[rows], 0.0);
    for (int c = 0; c < columns; ++c)
        belief[c] = prior[c] * (1.0 + (jitter ? jitter * (double(rng()) / 2147483648.0 - 1.) : 0.0));
    std::vector<int> order(rows);
    std::iota(order.begin(), order.end(), 0);
    if (schedule == 1) std::reverse(order.begin(), order.end());
    if (schedule == 2) shuffle(order);
    int minimum = rows + 1;
    double best_cost = std::numeric_limits<double>::infinity();
    for (int iteration = 0; iteration < iterations; ++iteration) {
        if (schedule == 3) shuffle(order);
        for (int r : order) {
            double first = 64.0, second = 64.0;
            int first_edge = -1, parity = target[r];
            for (int e = ptr[r]; e < ptr[r + 1]; ++e) {
                double x = belief[ids[e]] - messages[e];
                parity ^= x < 0.0;
                double magnitude = std::abs(x);
                if (magnitude < first) {
                    second = first; first = magnitude; first_edge = e;
                } else if (magnitude < second) {
                    second = magnitude;
                }
            }
            for (int e = ptr[r]; e < ptr[r + 1]; ++e) {
                int c = ids[e];
                double x = belief[c] - messages[e];
                double update = scale * (e == first_edge ? second : first);
                if (parity ^ (x < 0.0)) update = -update;
                messages[e] = (1.0 - damping) * update + damping * messages[e];
                belief[c] = x + messages[e];
            }
        }
        int unsatisfied = 0;
        for (int r = 0; r < rows; ++r) {
            int parity = target[r];
            for (int e = ptr[r]; e < ptr[r + 1]; ++e)
                parity ^= belief[ids[e]] < 0.0;
            unsatisfied += parity;
        }
        double cost = 0.0;
        if (unsatisfied <= minimum) {
            for (int c = 0; c < columns; ++c)
                if (belief[c] < 0.0) cost += prior[c];
            if (unsatisfied < minimum || cost < best_cost) {
                minimum = unsatisfied; best_cost = cost;
                std::copy(belief.begin(), belief.end(), best);
            }
        }
        if (!unsatisfied) break;
    }
    std::copy(belief.begin(), belief.end(), final);
    return minimum;
}
#endif
