#ifdef UNIT_fast_four
// Four-column proposals through an odd check and an exact three-column join.
// Every 140-bit response is compared in full. No private labels are inputs.
#include <array>
#include <algorithm>
#include <cstdint>
#include <limits>
#include <vector>
using U=uint64_t;using G=uint32_t;using H=std::array<U,3>;
struct Pair{U key;G a,b;};
static U rotate(U x,unsigned n){return(x<<n)|(x>>(64-n));}
static U hash(const H&h){return h[0]^rotate(h[1],21)^rotate(h[2],43);}
static U spread(U x){x^=x>>30;x*=0xbf58476d1ce4e5b9ULL;x^=x>>27;x*=0x94d049bb133111ebULL;return x^(x>>31);}
struct Index{
 std::vector<H> h;std::vector<double> cost;std::vector<G> grade;std::vector<Pair> pairs;std::vector<G> directory;std::array<std::vector<G>,140> incident;
 Index(G n,const U*hh,const double*c,const G*g):cost(c,c+n),grade(g,g+n){
  for(G i=0;i<n;i++){h.push_back({hh[3*i],hh[3*i+1],hh[3*i+2]});for(unsigned j=0;j<3;j++)for(U v=h.back()[j];v;v&=v-1){unsigned b=64*j+__builtin_ctzll(v);if(b<140)incident[b].push_back(i);}}
  pairs.reserve(U(n)*(n-1)/2);for(G a=0;a<n;a++)for(G b=a+1;b<n;b++)pairs.push_back({spread(hash(h[a])^hash(h[b])),a,b});
  std::sort(pairs.begin(),pairs.end(),[](const Pair&a,const Pair&b){return a.key<b.key;});
  directory.resize(65537);size_t pos=0;for(G b=0;b<65536;b++){while(pos<pairs.size()&&(pairs[pos].key>>48)<b)pos++;directory[b]=pos;}directory.back()=pairs.size();
 }
 int bit(const H&q)const{int best=-1;size_t degree=SIZE_MAX;for(unsigned j=0;j<3;j++)for(U v=q[j];v;v&=v-1){unsigned b=64*j+__builtin_ctzll(v);if(b<140&&incident[b].size()<degree){degree=incident[b].size();best=b;}}return best;}
 G find(const U*qq,G*out,double*scores){
  H q{qq[0],qq[1],qq[2]};int first=bit(q);if(first<0)return 0;
  std::array<double,8> best;best.fill(std::numeric_limits<double>::infinity());std::array<std::array<G,4>,8> rows;
  for(G a:incident[first]){
   H residual{q[0]^h[a][0],q[1]^h[a][1],q[2]^h[a][2]};int second=bit(residual);if(second<0)continue;U key=hash(residual);
   for(G b:incident[second]){if(b==a)continue;U need=spread(key^hash(h[b]));G prefix=need>>48;auto it=std::lower_bound(pairs.begin()+directory[prefix],pairs.begin()+directory[prefix+1],need,[](const Pair&p,U k){return p.key<k;});
    for(;it!=pairs.end()&&it->key==need;++it){G c=it->a,d=it->b;if(a==c||a==d||b==c||b==d)continue;
     if((h[a][0]^h[b][0]^h[c][0]^h[d][0])!=q[0]||(h[a][1]^h[b][1]^h[c][1]^h[d][1])!=q[1]||(h[a][2]^h[b][2]^h[c][2]^h[d][2])!=q[2])continue;
     std::array<G,4> ids{a,b,c,d};std::sort(ids.begin(),ids.end());double value=0;for(G g:ids)value+=cost[g];G label=grade[a]^grade[b]^grade[c]^grade[d];
     if(value<best[label]-1e-10||(value<=best[label]+1e-10&&ids<rows[label])){best[label]=value;rows[label]=ids;}
    }
   }
  }
  G n=0;for(G label=0;label<8;label++)if(best[label]<std::numeric_limits<double>::infinity()){scores[n]=best[label];for(G j=0;j<4;j++)out[n*4+j]=rows[label][j];n++;}return n;
 }
};
extern "C" void* four_create(G n,const U*h,const double*c,const G*g){return new Index(n,h,c,g);}
extern "C" G four_find(void*p,const U*q,G*out,double*scores){return static_cast<Index*>(p)->find(q,out,scores);}
#endif

#ifdef UNIT_native_local
// Exact local-list joins and response-preserving compactions. No private data.
#include <algorithm>
#include <array>
#include <cstdint>
#include <cstring>
#include <unordered_map>
#include <vector>
using U=uint64_t;using G=uint32_t;
template<size_t N>struct Key{std::array<U,N> a{};bool operator==(const Key&o)const{return a==o.a;}};
template<size_t N>struct Hash{size_t operator()(const Key<N>&k)const{U h=0x9e3779b97f4a7c15ULL;for(U v:k.a){v^=v>>30;v*=0xbf58476d1ce4e5b9ULL;v^=v>>27;h^=v+0x9e3779b97f4a7c15ULL+(h<<6)+(h>>2);}return h;}};
using H=Key<29>;using T=Key<5>;using R=Key<34>;using B=Key<5>;using Row=std::vector<G>;using Rows=std::vector<Row>;
struct RowHash{size_t operator()(const Row&r)const{U h=0x9e3779b97f4a7c15ULL;for(G g:r)h^=g+0x9e3779b97f4a7c15ULL+(h<<6)+(h>>2);return h;}};
struct Context{
 std::vector<H> hs,raw_hs;std::vector<T> tags;std::vector<double> costs;std::vector<G> loc,mask,plen,dec;
 std::unordered_map<R,G,Hash<34>> response;std::unordered_map<U,std::vector<G>> zero;
 std::unordered_map<H,std::vector<G>,Hash<29>> public_response;
 std::array<std::unordered_map<B,Rows,Hash<5>>,3> blocks;
 mutable std::unordered_map<Row,Row,RowHash> compact_cache;
 U gauge;Rows empty{Row{}};
 Context(G n,const U*h,const U*t,const U*raw,const double*c,const G*l,const G*m,const G*p,const G*d,U gauge_mask):costs(c,c+n),loc(l,l+n),mask(m,m+n),plen(p,p+n),dec(d,d+n),gauge(gauge_mask){
  hs.resize(n);raw_hs.resize(n);tags.resize(n);response.reserve(n*2);
  for(G g=0;g<n;g++){std::copy(h+29*g,h+29*(g+1),hs[g].a.begin());std::copy(raw+29*g,raw+29*(g+1),raw_hs[g].a.begin());std::copy(t+5*g,t+5*(g+1),tags[g].a.begin());R r;std::copy(hs[g].a.begin(),hs[g].a.end(),r.a.begin());std::copy(tags[g].a.begin(),tags[g].a.end(),r.a.begin()+29);response[r]=g;if(loc[g]!=UINT32_MAX&&!tags[g].a[0]&&!tags[g].a[1]&&!(tags[g].a[2]&((U(1)<<61)-1)))public_response[hs[g]].push_back(g);}
 }
 static U extract(const U*a,unsigned bit,unsigned width){U v=a[bit/64]>>(bit%64);if(bit%64&&bit%64+width>64)v|=a[bit/64+1]<<(64-bit%64);return width==64?v:v&((U(1)<<width)-1);}
 static B blockkey(const U*h,unsigned b){
  B out;unsigned src[3]={637+38*b,782+140*b,1314+140*b},len[3]={38,140,140},dst=0;
  for(int j=0;j<3;j++)for(unsigned at=0;at<len[j];){unsigned count=std::min(64-dst%64,len[j]-at);out.a[dst/64]|=extract(h,src[j]+at,count)<<(dst%64);dst+=count;at+=count;}return out;
 }
 double cost(const Row&gs)const{double c=0;for(G g:gs)c+=costs[g];return c;}
 R combined(const Row&gs)const{R r;for(G g:gs){for(int j=0;j<29;j++)r.a[j]^=hs[g].a[j];for(int j=0;j<5;j++)r.a[29+j]^=tags[g].a[j];}return r;}
 Row compact(Row current)const{
  std::sort(current.begin(),current.end());
  Row key=current;auto memo=compact_cache.find(key);if(memo!=compact_cache.end())return memo->second;
  while(current.size()>=2){Row best=current;double best_cost=cost(current);unsigned n=current.size();
   auto consider=[&](unsigned i,unsigned j,int k){R r;unsigned chosen[3]={i,j,unsigned(k)};unsigned count=k<0?2:3;
    for(unsigned at=0;at<count;at++){G g=current[chosen[at]];for(int w=0;w<29;w++)r.a[w]^=hs[g].a[w];for(int w=0;w<5;w++)r.a[29+w]^=tags[g].a[w];}
    auto found=response.find(r);if(found==response.end())return;Row other;
    for(unsigned at=0;at<n;at++)if(at!=i&&at!=j&&(k<0||at!=unsigned(k)))other.push_back(current[at]);
    auto at=std::lower_bound(other.begin(),other.end(),found->second);if(at!=other.end()&&*at==found->second)other.erase(at);else other.insert(at,found->second);
    double c=cost(other);if(c<best_cost-1e-10){best=std::move(other);best_cost=c;}
   };
   for(unsigned i=0;i<n;i++)for(unsigned j=i+1;j<n;j++)consider(i,j,-1);
   for(unsigned i=0;i<n;i++)for(unsigned j=i+1;j<n;j++)for(unsigned k=j+1;k<n;k++)consider(i,j,k);
   if(best==current)break;current=std::move(best);
  }if(compact_cache.size()<100000)compact_cache.emplace(std::move(key),current);return current;
 }
 bool admissible(const Row&gs,const U*target)const{
  H h;T tag;
  for(unsigned i=0;i<gs.size();i++){G g=gs[i];if(loc[g]==UINT32_MAX)return false;for(unsigned j=0;j<i;j++)if(loc[g]==loc[gs[j]])return false;for(int j=0;j<29;j++)h.a[j]^=raw_hs[g].a[j];for(int j=0;j<5;j++)tag.a[j]^=tags[g].a[j];}
  return !std::memcmp(h.a.data(),target,29*sizeof(U))&&!tag.a[0]&&!tag.a[1]&&!(tag.a[2]&((U(1)<<61)-1))&&!(extract(tag.a.data(),189,64)&gauge);
 }
 int refine(const U*target,G n,const G*input,G*out,double*score){
  Row current(input,input+n);std::sort(current.begin(),current.end());if(n>12||!admissible(current,target))return 0;
  for(unsigned step=0;step<32;step++){
   Row best=current;double best_cost=cost(current);unsigned size=current.size();
   auto consider=[&](unsigned i,int j,int k){H h;unsigned positions[3]={i,unsigned(j),unsigned(k)};unsigned count=k>=0?3:j>=0?2:1;for(unsigned z=0;z<count;z++)for(int w=0;w<29;w++)h.a[w]^=hs[current[positions[z]]].a[w];Row base;for(unsigned z=0;z<size;z++)if(z!=i&&(j<0||z!=unsigned(j))&&(k<0||z!=unsigned(k)))base.push_back(current[z]);
    auto test=[&](G replacement){Row candidate=base;if(replacement!=UINT32_MAX){auto at=std::lower_bound(candidate.begin(),candidate.end(),replacement);if(at!=candidate.end()&&*at==replacement)candidate.erase(at);else candidate.insert(at,replacement);}double c=cost(candidate);if(c<best_cost-1e-8&&admissible(candidate,target)){best=std::move(candidate);best_cost=c;}};
    bool zero=true;for(U v:h.a)zero&=!v;if(zero)test(UINT32_MAX);auto it=public_response.find(h);if(it!=public_response.end())for(G g:it->second)test(g);
   };
   for(unsigned i=0;i<size;i++)consider(i,-1,-1);
   for(unsigned i=0;i<size;i++)for(unsigned j=i+1;j<size;j++)consider(i,j,-1);
   for(unsigned i=0;i<size;i++)for(unsigned j=i+1;j<size;j++)for(unsigned k=j+1;k<size;k++)consider(i,j,k);
   if(best==current)break;current=std::move(best);
  }
  out[0]=current.size();for(unsigned i=0;i<current.size();i++)out[i+1]=current[i];*score=cost(current);return 1;
 }
 // The local list can supply approximate answers.
 // A physical alias collision or an unbound complete history uses the fallback
 // hierarchy. The full raw preparation record is checked before returning.
 int solve(const U*target,double bound,G*out,U*out_tag,double*score){
  const Rows* lists[3];
  for(unsigned b=0;b<3;b++){auto key=blockkey(target,b);bool z=true;for(U v:key.a)z&=v==0;if(z)lists[b]=&empty;else{auto it=blocks[b].find(key);if(it==blocks[b].end()||it->second.empty())return 0;lists[b]=&it->second;}}
  double best=1e100;Row best_groups;R best_response;bool have_best=false;
  auto emit=[&](Row groups,const R&r,int status){
   H raw;for(G g:groups)for(int j=0;j<29;j++)raw.a[j]^=raw_hs[g].a[j];if(std::memcmp(raw.a.data(),target,29*sizeof(U)))return 0;
   std::sort(groups.begin(),groups.end(),[&](G x,G y){return plen[x]!=plen[y]?plen[x]<plen[y]:x<y;});
   out[0]=groups.size();G decision=0;double exact=0;
   for(unsigned i=0;i<groups.size();i++){G g=groups[i];out[1+i]=g;out[7+i]=loc[g];out[13+i]=mask[g];decision^=dec[g];exact+=costs[g];}
   out[19]=decision;for(int j=0;j<5;j++)out_tag[j]=r.a[29+j];*score=exact;return status;
  };
  for(const Row&a:*lists[0])for(const Row&b:*lists[1])for(const Row&c:*lists[2]){
   Row gs=a;gs.insert(gs.end(),b.begin(),b.end());gs.insert(gs.end(),c.begin(),c.end());if(gs.size()>6)continue;
   Row sorted=gs;std::sort(sorted.begin(),sorted.end());if(std::adjacent_find(sorted.begin(),sorted.end())!=sorted.end())continue;
   R tag=combined(gs);U missing=extract(tag.a.data()+29,189,56);Rows variants;
   if(!missing)variants.push_back(gs);else if(gs.size()<6){auto it=zero.find(missing);if(it!=zero.end())for(G g:it->second)if(std::find(gs.begin(),gs.end(),g)==gs.end()){Row v=gs;v.push_back(g);variants.push_back(v);}}
   for(const Row&variant:variants){Rows expanded;
    if(variant.size()>=4&&cost(variant)>=bound-1e-8){Row folded=compact(variant);Row s=variant;std::sort(s.begin(),s.end());if(folded!=s)expanded.push_back(folded);}
    expanded.push_back(variant);
    for(Row groups:expanded){double lower=cost(groups);if(lower>best+1e-10)continue;R r=combined(groups);if(std::memcmp(r.a.data(),target,29*sizeof(U)))return 0;
     U beta=extract(r.a.data()+29,189,64);if(beta&gauge)continue;
     // Zero source-X is a required invariant of every local/zero group.
     if(r.a[29]||r.a[30]||(r.a[31]&((U(1)<<61)-1)))return 0;
     for(G g:groups)if(loc[g]==UINT32_MAX)return 0;
     for(unsigned i=0;i<groups.size();i++)for(unsigned j=0;j<i;j++)if(loc[groups[i]]==loc[groups[j]])return 0;
     // The first alias is individually minimal. Distinct first aliases attain
     // the same physical minimum as the original categorical assignments.
     Row assignment=groups;bool small=groups.size()<=4;
     std::sort(assignment.begin(),assignment.end(),[&](G x,G y){G a=small?std::min(4U,plen[x]):plen[x],b=small?std::min(4U,plen[y]):plen[y];return a!=b?a<b:x<y;});
     double candidate_score=cost(assignment);
     if(!have_best||candidate_score<best){best=candidate_score;best_groups=groups;best_response=r;have_best=true;}
     if(small&&candidate_score<bound-1e-8)return emit(groups,r,1);
    }
   }
  }return have_best?emit(best_groups,best_response,2):0;
 }
};
extern "C" void* local224_create(G n,const U*h,const U*t,const U*raw,const double*c,const G*l,const G*m,const G*p,const G*d,U gauge){return new Context(n,h,t,raw,c,l,m,p,d,gauge);}
extern "C" void local224_zero(void*p,U key,G n,const G*groups){static_cast<Context*>(p)->zero[key]=std::vector<G>(groups,groups+n);}
extern "C" void local224_blocks(void*p,G b,G n,const U*keys,const U*key_offsets,const U*row_offsets,const G*groups){auto&map=static_cast<Context*>(p)->blocks[b];if(map.size()+n>map.bucket_count()*map.max_load_factor())map.reserve((map.size()+n)*2);for(G i=0;i<n;i++){B key;std::copy(keys+5*i,keys+5*(i+1),key.a.begin());if(map.find(key)!=map.end())continue;Rows rows;for(U r=key_offsets[i];r<key_offsets[i+1];r++)rows.emplace_back(groups+row_offsets[r],groups+row_offsets[r+1]);map.emplace(key,std::move(rows));}}
extern "C" void local224_batch(void*p,G n,const U*targets,const double*bounds,G*success,G*out,U*tags,double*scores){auto*c=static_cast<Context*>(p);for(G i=0;i<n;i++)success[i]=c->solve(targets+29*i,bounds[i],out+20*i,tags+5*i,scores+i);}
extern "C" int local224_refine(void*p,const U*target,G n,const G*groups,G*out,double*score){return static_cast<Context*>(p)->refine(target,n,groups,out,score);}
#endif

#ifdef UNIT_local_four
#include <cstdint>
#include <vector>
#include <array>
#include <algorithm>
#include <unordered_map>
#include <queue>
#include <limits>
struct Pair {uint64_t key;uint32_t g,p;};
struct Candidate {double cost;std::array<uint32_t,4> ids;bool operator<(const Candidate&o)const{return cost<o.cost;}};
static uint64_t mix4(uint64_t x){x+=0x9e3779b97f4a7c15ULL;x=(x^(x>>30))*0xbf58476d1ce4e5b9ULL;x=(x^(x>>27))*0x94d049bb133111ebULL;return x^(x>>31);}
struct Four {
 uint32_t n,w;std::vector<uint64_t> h,hashes,weights,metas;std::vector<double> costs;std::vector<uint32_t> points;std::vector<std::vector<uint32_t>> groups;std::unordered_map<uint64_t,uint32_t> by_meta;std::vector<std::vector<Pair>> tables;std::vector<bool> ready;
 uint64_t fingerprint(const uint64_t*v){uint64_t k=0;for(uint32_t j=0;j<w;j++){auto x=v[j];while(x){auto b=__builtin_ctzll(x);x&=x-1;k^=weights[64*j+b];}}return k;}
 Four(uint32_t N,uint32_t W,const uint64_t*H,const double*C,uint32_t np,const uint32_t*P):n(N),w(W),h(H,H+size_t(N)*W),costs(C,C+N),points(P,P+np){
  for(uint32_t i=0;i<64*w;i++)weights.push_back(mix4(2410239101ULL+i));
  for(uint32_t g=0;g<n;g++){hashes.push_back(fingerprint(&h[size_t(g)*w]));metas.push_back(h[size_t(g)*w]&((1ULL<<38)-1));}
  auto ms=metas;std::sort(ms.begin(),ms.end());ms.erase(std::unique(ms.begin(),ms.end()),ms.end());
  groups.resize(ms.size());tables.resize(ms.size());ready.resize(ms.size(),false);for(uint32_t i=0;i<ms.size();i++)by_meta[ms[i]]=i;
  for(uint32_t g=0;g<n;g++)groups[by_meta[metas[g]]].push_back(g);metas=ms;
 }
 const std::vector<Pair>&table(uint32_t s){if(ready[s])return tables[s];auto&v=tables[s];v.reserve(groups[s].size()*points.size());for(auto g:groups[s])for(auto p:points)if(g!=p)v.push_back({hashes[g]^hashes[p],g,p});std::sort(v.begin(),v.end(),[](const Pair&a,const Pair&b){return a.key<b.key;});ready[s]=true;return v;}
 uint64_t find(const uint64_t*q,uint32_t keep,uint32_t*out,double*costout){
  auto key=fingerprint(q),d=q[0]&((1ULL<<38)-1);std::priority_queue<Candidate> heap;uint64_t matches=0;
  for(uint32_t ia=0;ia<groups.size();ia++)for(uint32_t ib=ia;ib<groups.size();ib++){
   auto cmeta=d^metas[ia]^metas[ib];if(cmeta<metas[ib])continue;auto it=by_meta.find(cmeta);if(it==by_meta.end())continue;
   std::array<uint32_t,3> pattern{ia,ib,it->second};std::sort(pattern.begin(),pattern.end(),[&](auto a,auto b){return groups[a].size()<groups[b].size();});
   const auto&tab=table(pattern[2]);
   for(auto a:groups[pattern[0]])for(auto b:groups[pattern[1]]){
    if(a==b||(pattern[0]==pattern[1]&&b<a))continue;auto need=key^hashes[a]^hashes[b];auto jt=std::lower_bound(tab.begin(),tab.end(),need,[](const Pair&v,uint64_t k){return v.key<k;});
    for(;jt!=tab.end()&&jt->key==need;++jt){auto c=jt->g,p=jt->p;if(a==c||a==p||b==c||b==p)continue;double cost=costs[a]+costs[b]+costs[c]+costs[p];if(heap.size()>=keep&&cost>heap.top().cost)continue;bool exact=true;
     for(uint32_t j=0;j<w;j++)if((h[size_t(a)*w+j]^h[size_t(b)*w+j]^h[size_t(c)*w+j]^h[size_t(p)*w+j])!=q[j]){exact=false;break;}if(!exact)continue;
     matches++;Candidate v{cost,{a,b,c,p}};if(heap.size()<keep)heap.push(v);else if(v.cost<heap.top().cost){heap.pop();heap.push(v);}
    }
   }
  }
  std::vector<Candidate> result;while(!heap.empty()){result.push_back(heap.top());heap.pop();}std::sort(result.begin(),result.end(),[](const Candidate&a,const Candidate&b){return a.cost<b.cost;});for(size_t i=0;i<result.size();i++){costout[i]=result[i].cost;for(uint32_t j=0;j<4;j++)out[4*i+j]=result[i].ids[j];}return result.size();
 }
};
extern "C" {
void* local_four_create(uint32_t n,uint32_t w,const uint64_t*h,const double*c,uint32_t np,const uint32_t*p){return new Four(n,w,h,c,np,p);}
void local_four_destroy(void*p){delete static_cast<Four*>(p);}
uint64_t local_four_find(void*p,const uint64_t*q,uint32_t keep,uint32_t*out,double*cost){return static_cast<Four*>(p)->find(q,keep,out,cost);}
}
#endif

#if defined(UNIT_search) || defined(UNIT_meta_four)
#include <cstdint>
#include <cstddef>
#include <vector>
#include <unordered_map>
#include <algorithm>
#include <queue>
#include <limits>
#include <cmath>
#include <array>
#include <stdexcept>

struct Key {uint64_t a,b; bool operator==(const Key&o)const{return a==o.a&&b==o.b;}};
struct Hash {size_t operator()(const Key&k)const{return k.a^(k.b+0x9e3779b97f4a7c15ULL+(k.a<<6)+(k.a>>2));}};
static uint64_t mix(uint64_t x){x+=0x9e3779b97f4a7c15ULL;x=(x^(x>>30))*0xbf58476d1ce4e5b9ULL;x=(x^(x>>27))*0x94d049bb133111ebULL;return x^(x>>31);}
struct Candidate {double cost;uint32_t a,b,c;bool operator<(const Candidate&o)const{return cost<o.cost;}};
struct PairSum {uint64_t key;uint32_t a,b;};
struct TripleSum {uint64_t key;uint32_t a,b,c;};
template<class T>static void make_directory(const std::vector<T>&entries,std::vector<uint32_t>&dir){
 dir.resize(65537);size_t pos=0;for(unsigned b=0;b<65536;b++){while(pos<entries.size()&&(entries[pos].key>>48)<b)pos++;dir[b]=pos;}dir.back()=entries.size();
}
template<class T>static auto locate(const std::vector<T>&entries,const std::vector<uint32_t>&dir,uint64_t key){
 unsigned b=key>>48;return std::lower_bound(entries.begin()+dir[b],entries.begin()+dir[b+1],key,[](const T&v,uint64_t k){return v.key<k;});
}
struct Index {
 uint32_t n,w; std::vector<uint64_t> h,tags;
 std::vector<double> costs; std::vector<Key> hashes,weights;
 std::unordered_map<Key,std::vector<uint32_t>,Hash> buckets;
 std::vector<std::vector<uint32_t>> incident;
 std::vector<std::vector<uint32_t>> prep_groups;
 std::vector<uint32_t> prep_id;
 std::vector<Key> prep_hashes;
 std::vector<uint32_t> prep_representatives;
 uint32_t zero_prep=0;
 std::vector<std::array<uint32_t,3>> prep_triangles;
 std::unordered_map<Key,std::vector<std::pair<uint32_t,uint32_t>>,Hash> neutral_pairs;
 uint64_t neutral_pair_count=0;
 bool fast_ready=false;
 std::vector<PairSum> zero_pairs;
 std::vector<TripleSum> triangle_sums;
 std::vector<uint32_t> zero_dir,triangle_dir;
 Key fingerprint(const uint64_t*v)const{
  Key k{0,0};for(uint32_t j=0;j<w;j++){auto x=v[j];while(x){auto b=__builtin_ctzll(x);x&=x-1;k.a^=weights[64*j+b].a;k.b^=weights[64*j+b].b;}}return k;
 }
 Index(uint32_t count,uint32_t width,const uint64_t*values,const uint64_t*ts,const double*cs):
  n(count),w(width),h(values,values+size_t(n)*w),tags(ts,ts+size_t(n)*5),costs(cs,cs+n),incident(64*w){
  for(uint32_t i=0;i<64*w;i++)weights.push_back({mix(i+2410176101ULL),mix(i+12410176101ULL)});
  buckets.reserve(2*n);
  for(uint32_t i=0;i<n;i++){
   auto k=fingerprint(&h[size_t(i)*w]);hashes.push_back(k);buckets[k].push_back(i);
   for(uint32_t j=0;j<w;j++){auto x=h[size_t(i)*w+j];while(x){auto b=__builtin_ctzll(x);x&=x-1;incident[64*j+b].push_back(i);}}
  }
  std::unordered_map<Key,std::vector<uint32_t>,Hash> pp;
  auto same_prep=[&](uint32_t a,uint32_t b){
   for(uint32_t j=0;j<13;j++){uint64_t mask=j==12?((1ULL<<14)-1):~0ULL;
    if((h[size_t(a)*w+j]&mask)!=(h[size_t(b)*w+j]&mask))return false;}return true;
  };
  for(uint32_t i=0;i<n;i++){
   std::vector<uint64_t> v(w,0);bool zero=true;
   for(uint32_t j=0;j<13;j++){v[j]=h[size_t(i)*w+j]&(j==12?((1ULL<<14)-1):~0ULL);zero=zero&&!v[j];}
   auto k=fingerprint(v.data());uint32_t id=prep_groups.size();
   auto it=pp.find(k);if(it!=pp.end())for(auto possible:it->second)if(same_prep(i,prep_representatives[possible])){id=possible;break;}
   if(id==prep_groups.size()){prep_groups.push_back({});prep_hashes.push_back(k);prep_representatives.push_back(i);pp[k].push_back(id);}
   prep_groups[id].push_back(i);prep_id.push_back(id);if(zero)zero_prep=id;
  }
  for(uint32_t p=0;p<prep_groups.size();p++){
   if(p==zero_prep)continue;auto&g=prep_groups[p];
   for(size_t a=0;a<g.size();a++)for(size_t b=a+1;b<g.size();b++){
    auto i=g[a],j=g[b];auto k=Key{hashes[i].a^hashes[j].a,hashes[i].b^hashes[j].b};
    neutral_pairs[k].push_back({i,j});neutral_pair_count++;
   }
  }
  for(uint32_t a=0;a<prep_groups.size();a++){
   if(a==zero_prep)continue;
   for(uint32_t b=a+1;b<prep_groups.size();b++){
    if(b==zero_prep)continue;auto k=Key{prep_hashes[a].a^prep_hashes[b].a,prep_hashes[a].b^prep_hashes[b].b};
    auto it=pp.find(k);if(it==pp.end())continue;
    for(auto c:it->second){if(c<=b||c==zero_prep)continue;bool exact=true;
     for(uint32_t j=0;j<13;j++){uint64_t mask=j==12?((1ULL<<14)-1):~0ULL;
      if((h[size_t(prep_representatives[a])*w+j]^h[size_t(prep_representatives[b])*w+j]^h[size_t(prep_representatives[c])*w+j])&mask){exact=false;break;}}
     if(exact)prep_triangles.push_back({a,b,c});
    }
   }
  }
 }
 uint64_t target_phase=0;
 bool phase_possible(uint32_t a,uint32_t b,uint32_t c)const{
  uint64_t s0=tags[5*a]^tags[5*b]^tags[5*c],s1=tags[5*a+1]^tags[5*b+1]^tags[5*c+1];
  uint64_t s2=tags[5*a+2]^tags[5*b+2]^tags[5*c+2];
  if(s0||s1||(s2&((1ULL<<61)-1)))return true;
  uint64_t s3=tags[5*a+3]^tags[5*b+3]^tags[5*c+3];
  return (((s2>>61)|(s3<<3))&((1ULL<<56)-1))==target_phase;
 }
 bool blocks_ready=false;
 std::array<std::unordered_map<uint64_t,uint32_t>,3> block_groups;
 std::array<std::unordered_map<uint64_t,std::vector<std::array<uint32_t,2>>>,3> block_pairs;
 std::array<std::unordered_map<uint64_t,std::vector<std::array<uint32_t,3>>>,3> block_triples;
 uint64_t meta(const uint64_t*q,int b)const{
  int bit=637+38*b,j=bit/64,r=bit%64;
  return ((q[j]>>r)|(q[j+1]<<(64-r)))&((1ULL<<38)-1);
 }
 bool source_zero(const uint64_t*q)const{
  for(int j=0;j<10;j++)if(q[j]&(j==9?((1ULL<<61)-1):~0ULL))return false;
  return true;
 }
 void ensure_blocks(){
  if(blocks_ready)return;
  for(uint32_t g=0;g<prep_groups.size();g++){
   auto*q=&h[size_t(prep_representatives[g])*w];
   if(!source_zero(q))continue;
   int b0=-1;
   for(int b=0;b<3;b++)if(meta(q,b)){if(b0>=0)throw std::runtime_error("Cross-block native preparation signature");b0=b;}
   if(b0>=0)block_groups[b0][meta(q,b0)]=g;
  }
  blocks_ready=true;
 }
 const std::vector<std::array<uint32_t,2>>& pairs_for(int b,uint64_t d){
  auto&cache=block_pairs[b];auto it=cache.find(d);if(it!=cache.end())return it->second;
  std::vector<std::array<uint32_t,2>> out;
  for(auto [a,g]:block_groups[b]){auto jt=block_groups[b].find(a^d);if(jt!=block_groups[b].end()&&g<jt->second)out.push_back({g,jt->second});}
  return cache.emplace(d,std::move(out)).first->second;
 }
 const std::vector<std::array<uint32_t,3>>& triples_for(int b,uint64_t d){
  auto&cache=block_triples[b];auto it=cache.find(d);if(it!=cache.end())return it->second;
  std::vector<std::array<uint32_t,3>> out;
  for(auto [a,ga]:block_groups[b])for(auto [bb,gb]:block_groups[b]){
   if(ga>=gb)continue;auto jt=block_groups[b].find(a^bb^d);
   if(jt!=block_groups[b].end()&&gb<jt->second)out.push_back({ga,gb,jt->second});
  }
  return cache.emplace(d,std::move(out)).first->second;
 }
 template<class Emit> void pattern3(std::array<uint32_t,3> pat,const Key&key,Emit emit){
  std::sort(pat.begin(),pat.end(),[&](auto a,auto b){return prep_groups[a].size()<prep_groups[b].size();});
  for(auto a:prep_groups[pat[0]])for(auto b:prep_groups[pat[1]]){
   auto it=buckets.find({key.a^hashes[a].a^hashes[b].a,key.b^hashes[a].b^hashes[b].b});
   if(it!=buckets.end())for(auto c:it->second)if(prep_id[c]==pat[2])emit(a,b,c);
  }
 }
 template<class Emit> bool nonzero_triples(const uint64_t*q,Emit emit){
  if(!source_zero(q))throw std::runtime_error("Unselected source preparation");
  std::vector<int> active;uint64_t ds[3];for(int b=0;b<3;b++){ds[b]=meta(q,b);if(ds[b])active.push_back(b);}
  if(active.empty())return false;
  ensure_blocks();auto key=fingerprint(q);uint32_t gs[3];
  for(auto b:active){auto it=block_groups[b].find(ds[b]);if(it==block_groups[b].end())return true;gs[b]=it->second;}
  if(active.size()==3){pattern3({gs[0],gs[1],gs[2]},key,emit);return true;}
  if(active.size()==2){
   int a=active[0],b=active[1];pattern3({zero_prep,gs[a],gs[b]},key,emit);
   for(auto pair:pairs_for(a,ds[a]))pattern3({pair[0],pair[1],gs[b]},key,emit);
   for(auto pair:pairs_for(b,ds[b]))pattern3({pair[0],pair[1],gs[a]},key,emit);
   return true;
  }
  int b=active[0];auto target=gs[b];
  // One target signature and either two zero signatures or an arbitrary
  // equal nonzero-signature pair, including source preparation faults.
  for(auto a:prep_groups[target]){
   auto ka=Key{key.a^hashes[a].a,key.b^hashes[a].b};
   if(fast_ready){
    auto it=locate(zero_pairs,zero_dir,ka.a);
    for(;it!=zero_pairs.end()&&it->key==ka.a;++it)emit(a,it->a,it->b);
   }else for(auto c:prep_groups[zero_prep]){
    auto it=buckets.find({ka.a^hashes[c].a,ka.b^hashes[c].b});
    if(it!=buckets.end())for(auto d:it->second)if(c<d&&prep_id[d]==zero_prep)emit(a,c,d);
   }
   auto it=neutral_pairs.find(ka);if(it!=neutral_pairs.end())for(auto pair:it->second)emit(a,pair.first,pair.second);
  }
  for(auto pair:pairs_for(b,ds[b]))pattern3({zero_prep,pair[0],pair[1]},key,emit);
  for(auto pat:triples_for(b,ds[b]))pattern3(pat,key,emit);
  return true;
 }

};
extern "C" {
void* ml_index_create(uint32_t n,uint32_t w,const uint64_t*h,const uint64_t*t,const double*c){return new Index(n,w,h,t,c);}
void ml_set_observed_phase(void*p,uint64_t phase){static_cast<Index*>(p)->target_phase=phase;}
void ml_index_destroy(void*p){delete static_cast<Index*>(p);}
void ml_index_stats(void*p,uint64_t*out){auto&m=*static_cast<Index*>(p);out[0]=m.prep_groups.size();out[1]=m.prep_groups[m.zero_prep].size();out[2]=m.neutral_pair_count;out[3]=m.prep_triangles.size();}
void ml_fast_size(void*p,uint64_t*out){
 auto&m=*static_cast<Index*>(p);auto z=m.prep_groups[m.zero_prep].size();out[0]=z*(z-1)/2;out[1]=0;
 for(auto t:m.prep_triangles)out[1]+=uint64_t(m.prep_groups[t[0]].size())*m.prep_groups[t[1]].size()*m.prep_groups[t[2]].size();
}
bool ml_prepare_fast(void*p,uint64_t max_entries){
 auto&m=*static_cast<Index*>(p);uint64_t sizes[2];ml_fast_size(p,sizes);
 if(sizes[0]+sizes[1]>max_entries)return false;
 auto&g=m.prep_groups[m.zero_prep];m.zero_pairs.reserve(sizes[0]);
 for(size_t i=0;i<g.size();i++)for(size_t j=i+1;j<g.size();j++)m.zero_pairs.push_back({m.hashes[g[i]].a^m.hashes[g[j]].a,g[i],g[j]});
 std::sort(m.zero_pairs.begin(),m.zero_pairs.end(),[](auto&a,auto&b){return a.key<b.key;});
 m.triangle_sums.reserve(sizes[1]);
 for(auto patterns:m.prep_triangles)for(auto a:m.prep_groups[patterns[0]])for(auto b:m.prep_groups[patterns[1]])for(auto c:m.prep_groups[patterns[2]]){
  m.triangle_sums.push_back({m.hashes[a].a^m.hashes[b].a^m.hashes[c].a,a,b,c});
 }
 std::sort(m.triangle_sums.begin(),m.triangle_sums.end(),[](auto&a,auto&b){return a.key<b.key;});
 make_directory(m.zero_pairs,m.zero_dir);make_directory(m.triangle_sums,m.triangle_dir);m.fast_ready=true;return true;
}
uint64_t ml_search_two(void*p,const uint64_t*q,uint32_t*out,uint64_t capacity){
 auto&m=*static_cast<Index*>(p);auto key=m.fingerprint(q);uint64_t count=0;
 bool nonzero_prep=false;for(uint32_t j=0;j<13;j++)nonzero_prep|=bool(q[j]&(j==12?((1ULL<<14)-1):~0ULL));
 auto emit=[&](uint32_t a,uint32_t b){
  for(uint32_t j=0;j<m.w;j++)if((m.h[size_t(a)*m.w+j]^m.h[size_t(b)*m.w+j])!=q[j])return;
  if(count<capacity){out[2*count]=a;out[2*count+1]=b;}count++;
 };
 if(nonzero_prep){
  for(uint32_t a=0;a<m.n;a++){
   Key k{key.a^m.hashes[a].a,key.b^m.hashes[a].b};auto it=m.buckets.find(k);if(it==m.buckets.end())continue;
   for(auto b:it->second)if(b>=a)emit(a,b);
  }
  return count;
 }
 for(auto a:m.prep_groups[m.zero_prep]){
  Key k{key.a^m.hashes[a].a,key.b^m.hashes[a].b};auto it=m.buckets.find(k);if(it==m.buckets.end())continue;
  for(auto b:it->second)if(b>=a&&m.prep_id[b]==m.zero_prep)emit(a,b);
 }
 auto it=m.neutral_pairs.find(key);if(it!=m.neutral_pairs.end())for(auto ab:it->second)emit(ab.first,ab.second);
 return count;
}
uint64_t ml_search_three_structured(void*p,const uint64_t*q,double cap,uint32_t keep,uint32_t*out,double*lower,double*stats){
 auto&m=*static_cast<Index*>(p);auto key=m.fingerprint(q);std::priority_queue<Candidate> heap;uint64_t matches=0;double dropped=INFINITY;
 auto emit=[&](uint32_t a,uint32_t b,uint32_t c){
  if(a==b||a==c||b==c)return;double cost=m.costs[a]+m.costs[b]+m.costs[c];if(cost>cap)return;
  for(uint32_t j=0;j<m.w;j++)if((m.h[size_t(a)*m.w+j]^m.h[size_t(b)*m.w+j]^m.h[size_t(c)*m.w+j])!=q[j])return;
  if(!m.phase_possible(a,b,c))return;matches++;Candidate value{cost,a,b,c};
  if(heap.size()<keep)heap.push(value);else if(cost<heap.top().cost){dropped=std::min(dropped,heap.top().cost);heap.pop();heap.push(value);}else dropped=std::min(dropped,cost);
 };
 if(m.nonzero_triples(q,emit)){
  std::vector<Candidate> values;while(!heap.empty()){values.push_back(heap.top());heap.pop();}
  std::sort(values.begin(),values.end(),[](auto&a,auto&b){return a.cost<b.cost;});
  for(size_t i=0;i<values.size();i++){out[3*i]=values[i].a;out[3*i+1]=values[i].b;out[3*i+2]=values[i].c;lower[i]=values[i].cost;}
  stats[0]=matches;stats[1]=0;stats[2]=dropped;return values.size();
 }
 // The preparation detector prefix is known zero for this remaining sector.
 for(uint32_t j=0;j<13;j++)if(q[j]&(j==12?((1ULL<<14)-1):~0ULL)){stats[0]=-1;return 0;}
 uint32_t bit=0;size_t degree=std::numeric_limits<size_t>::max();
 for(uint32_t j=0;j<m.w;j++){auto x=q[j];while(x){auto b=__builtin_ctzll(x);x&=x-1;size_t d=0;
  for(auto i:m.incident[64*j+b])if(m.prep_id[i]==m.zero_prep)d++;
  if(d<degree){degree=d;bit=64*j+b;}}}
 if(degree!=std::numeric_limits<size_t>::max()){
  for(auto a:m.incident[bit]){if(m.prep_id[a]!=m.zero_prep)continue;
   auto ka=Key{key.a^m.hashes[a].a,key.b^m.hashes[a].b};
   if(m.fast_ready){
    auto it=locate(m.zero_pairs,m.zero_dir,ka.a);
    for(;it!=m.zero_pairs.end()&&it->key==ka.a;++it){
     auto b=it->a,c=it->b;
     if(a==b||a==c)continue;
     if(b<a&&((m.h[size_t(b)*m.w+bit/64]>>(bit%64))&1))continue;
     if(c<a&&((m.h[size_t(c)*m.w+bit/64]>>(bit%64))&1))continue;
     emit(a,b,c);
    }
   }else for(auto b:m.prep_groups[m.zero_prep]){
    if(b==a||(b<a&&((m.h[size_t(b)*m.w+bit/64]>>(bit%64))&1)))continue;
    auto kb=Key{ka.a^m.hashes[b].a,ka.b^m.hashes[b].b};auto it=m.buckets.find(kb);if(it==m.buckets.end())continue;
    for(auto c:it->second){if(c<=b||c==a||m.prep_id[c]!=m.zero_prep)continue;
     if(c<a&&((m.h[size_t(c)*m.w+bit/64]>>(bit%64))&1))continue;emit(a,b,c);}
   }
  }
 }
 // Exactly one zero-prefix fault and a nonzero-prefix matching pair.
 for(auto a:m.prep_groups[m.zero_prep]){
  auto k=Key{key.a^m.hashes[a].a,key.b^m.hashes[a].b};auto it=m.neutral_pairs.find(k);if(it==m.neutral_pairs.end())continue;
  for(auto pair:it->second)emit(a,pair.first,pair.second);
 }
 // Three distinct nonzero preparation signatures that XOR to zero.
 if(m.fast_ready){
  auto it=locate(m.triangle_sums,m.triangle_dir,key.a);
  for(;it!=m.triangle_sums.end()&&it->key==key.a;++it)emit(it->a,it->b,it->c);
 }else for(auto patterns:m.prep_triangles){
  std::sort(patterns.begin(),patterns.end(),[&](auto a,auto b){return m.prep_groups[a].size()<m.prep_groups[b].size();});
  for(auto a:m.prep_groups[patterns[0]])for(auto b:m.prep_groups[patterns[1]]){
   auto k=Key{key.a^m.hashes[a].a^m.hashes[b].a,key.b^m.hashes[a].b^m.hashes[b].b};auto it=m.buckets.find(k);if(it==m.buckets.end())continue;
   for(auto c:it->second)if(m.prep_id[c]==patterns[2])emit(a,b,c);
  }
 }
 std::vector<Candidate> values;while(!heap.empty()){values.push_back(heap.top());heap.pop();}
 std::sort(values.begin(),values.end(),[](auto&a,auto&b){return a.cost<b.cost;});
 for(size_t i=0;i<values.size();i++){out[3*i]=values[i].a;out[3*i+1]=values[i].b;out[3*i+2]=values[i].c;lower[i]=values[i].cost;}
 stats[0]=matches;stats[1]=degree;stats[2]=dropped;return values.size();
}
uint64_t ml_search_three(void*p,const uint64_t*q,double cap,uint32_t keep,uint32_t*out,double*lower,double*stats){
 auto&m=*static_cast<Index*>(p);uint32_t bit=0;size_t degree=std::numeric_limits<size_t>::max();
 for(uint32_t j=0;j<m.w;j++){auto x=q[j];while(x){auto b=__builtin_ctzll(x);x&=x-1;auto d=m.incident[64*j+b].size();if(d<degree){degree=d;bit=64*j+b;}}}
 // The empty fault set explains the zero syndrome.
 if(degree==std::numeric_limits<size_t>::max()){stats[0]=stats[1]=0;stats[2]=INFINITY;return 0;}
 auto key=m.fingerprint(q);std::priority_queue<Candidate> heap;uint64_t matches=0;double dropped=INFINITY;
 for(auto a:m.incident[bit]){
  auto ka=Key{key.a^m.hashes[a].a,key.b^m.hashes[a].b};
  for(uint32_t b=0;b<m.n;b++){
   if(b==a)continue;
   if(b<a && ((m.h[size_t(b)*m.w+bit/64]>>(bit%64))&1))continue;
   if(m.costs[a]+m.costs[b]>cap)continue;
   auto kb=Key{ka.a^m.hashes[b].a,ka.b^m.hashes[b].b};auto it=m.buckets.find(kb);if(it==m.buckets.end())continue;
   for(auto c:it->second){
    if(c<=b||c==a)continue;
    if(c<a && ((m.h[size_t(c)*m.w+bit/64]>>(bit%64))&1))continue;
    double cost=m.costs[a]+m.costs[b]+m.costs[c];if(cost>cap)continue;
    bool exact=true;for(uint32_t j=0;j<m.w;j++)if((m.h[size_t(a)*m.w+j]^m.h[size_t(b)*m.w+j]^m.h[size_t(c)*m.w+j])!=q[j]){exact=false;break;}
    if(!exact||!m.phase_possible(a,b,c))continue;
    matches++;Candidate value{cost,a,b,c};
    if(heap.size()<keep)heap.push(value);
    else if(cost<heap.top().cost){dropped=std::min(dropped,heap.top().cost);heap.pop();heap.push(value);}
    else dropped=std::min(dropped,cost);
   }
  }
 }
 std::vector<Candidate> values;while(!heap.empty()){values.push_back(heap.top());heap.pop();}
 std::sort(values.begin(),values.end(),[](auto&a,auto&b){return a.cost<b.cost;});
 for(size_t i=0;i<values.size();i++){out[3*i]=values[i].a;out[3*i+1]=values[i].b;out[3*i+2]=values[i].c;lower[i]=values[i].cost;}
 stats[0]=matches;stats[1]=degree;stats[2]=dropped;return values.size();
}
}
#endif

#ifdef UNIT_meta_four
// Four-response proposals sharing the already-built three-response index.
// This is a proposal search, not a complete fourth-order optimality proof.
struct C4 { double cost; std::array<uint32_t,4> g; bool operator<(C4 const&o)const{return cost<o.cost;} };
extern "C" uint64_t ml_four_proposals(void*p,const uint64_t*q,uint64_t phase,double cap,uint32_t keep,uint32_t*out,double*costs){
 auto&m=*static_cast<Index*>(p);m.ensure_blocks();auto key=m.fingerprint(q);
 std::priority_queue<C4> heap;
 auto emit=[&](uint32_t a,uint32_t b,uint32_t c,uint32_t d){
  std::array<uint32_t,4> ids{a,b,c,d};std::sort(ids.begin(),ids.end());
  for(int j=1;j<4;j++)if(ids[j]==ids[j-1])return;
  double cost=m.costs[a]+m.costs[b]+m.costs[c]+m.costs[d];if(cost>cap)return;
  for(uint32_t j=0;j<m.w;j++)if((m.h[size_t(a)*m.w+j]^m.h[size_t(b)*m.w+j]^m.h[size_t(c)*m.w+j]^m.h[size_t(d)*m.w+j])!=q[j])return;
  uint64_t ss[4]{};for(auto g:ids)for(int j=0;j<4;j++)ss[j]^=m.tags[5*g+j];
  if(!ss[0]&&!ss[1]&&!(ss[2]&((1ULL<<61)-1))&&(((ss[2]>>61)|(ss[3]<<3))&((1ULL<<56)-1))!=phase)return;
  if(heap.size()<keep)heap.push({cost,ids});else if(cost<heap.top().cost){heap.pop();heap.push({cost,ids});}
 };
 auto pattern=[&](std::array<uint32_t,4> pat){
  std::sort(pat.begin(),pat.end(),[&](auto a,auto b){return m.prep_groups[a].size()<m.prep_groups[b].size();});
  for(auto a:m.prep_groups[pat[0]])for(auto b:m.prep_groups[pat[1]])for(auto c:m.prep_groups[pat[2]]){
   auto it=m.buckets.find({key.a^m.hashes[a].a^m.hashes[b].a^m.hashes[c].a,key.b^m.hashes[a].b^m.hashes[b].b^m.hashes[c].b});
   if(it!=m.buckets.end())for(auto d:it->second)if(m.prep_id[d]==pat[3])emit(a,b,c,d);
  }
 };
 int active[3],n=0;uint64_t ds[3];uint32_t gs[3];
 for(int b=0;b<3;b++)if((ds[b]=m.meta(q,b))){active[n++]=b;auto it=m.block_groups[b].find(ds[b]);if(it==m.block_groups[b].end())return 0;gs[b]=it->second;}
 if(n==3){
  pattern({m.zero_prep,gs[0],gs[1],gs[2]});
  for(int b=0;b<3;b++)for(auto pair:m.pairs_for(b,ds[b]))pattern({pair[0],pair[1],gs[(b+1)%3],gs[(b+2)%3]});
 }else if(n==2){
  int a=active[0],b=active[1];
  // Two zero-prefix faults, or any cancelling nonzero-prefix pair.
  for(auto i:m.prep_groups[gs[a]])for(auto j:m.prep_groups[gs[b]]){
   auto k=Key{key.a^m.hashes[i].a^m.hashes[j].a,key.b^m.hashes[i].b^m.hashes[j].b};
   if(m.fast_ready){auto it=std::lower_bound(m.zero_pairs.begin(),m.zero_pairs.end(),k.a,[](auto&v,uint64_t x){return v.key<x;});for(;it!=m.zero_pairs.end()&&it->key==k.a;++it)emit(i,j,it->a,it->b);}
   auto it=m.neutral_pairs.find(k);if(it!=m.neutral_pairs.end())for(auto pair:it->second)emit(i,j,pair.first,pair.second);
  }
  for(auto pair:m.pairs_for(a,ds[a]))pattern({m.zero_prep,pair[0],pair[1],gs[b]});
  for(auto pair:m.pairs_for(b,ds[b]))pattern({m.zero_prep,pair[0],pair[1],gs[a]});
  for(auto aa:m.pairs_for(a,ds[a]))for(auto bb:m.pairs_for(b,ds[b]))pattern({aa[0],aa[1],bb[0],bb[1]});
  for(auto triple:m.triples_for(a,ds[a]))pattern({triple[0],triple[1],triple[2],gs[b]});
  for(auto triple:m.triples_for(b,ds[b]))pattern({triple[0],triple[1],triple[2],gs[a]});
 }else if(n==1){
  int b=active[0];std::vector<uint64_t> residual(m.w);std::vector<uint32_t> triples(3*1024);std::vector<double> lower(1024);double stats[3];
  auto old=m.target_phase;
  for(auto a:m.prep_groups[gs[b]]){
   for(uint32_t j=0;j<m.w;j++)residual[j]=q[j]^m.h[size_t(a)*m.w+j];
   uint64_t beta=((m.tags[5*a+2]>>61)|(m.tags[5*a+3]<<3))&((1ULL<<56)-1);m.target_phase=phase^beta;
   auto count=ml_search_three_structured(p,residual.data(),cap-m.costs[a],1024,triples.data(),lower.data(),stats);
   for(uint64_t j=0;j<count;j++)emit(a,triples[3*j],triples[3*j+1],triples[3*j+2]);
  }
  m.target_phase=old;
 }
 std::vector<C4> values;while(!heap.empty()){values.push_back(heap.top());heap.pop();}
 std::sort(values.begin(),values.end(),[](auto&a,auto&b){return a.cost<b.cost;});
 for(size_t i=0;i<values.size();i++){for(int j=0;j<4;j++)out[4*i+j]=values[i].g[j];costs[i]=values[i].cost;}
 return values.size();
}
#endif

#ifdef UNIT_native_data_lookup
#include <stdint.h>
#include <array>
#include <vector>
#include <algorithm>

struct Key {
    std::array<uint64_t,3> w;
    uint64_t fingerprint;
    bool operator==(const Key& other)const{return w==other.w;}
};
static uint64_t mix(uint64_t v){v^=v>>30;v*=0xbf58476d1ce4e5b9ULL;v^=v>>27;
    v*=0x94d049bb133111ebULL;return v^(v>>31);}
struct Entry {Key key;int32_t support[2];int length;};
struct Bucket {uint64_t fingerprint;uint32_t id;};
struct Index {
    std::vector<Key> columns;
    std::vector<Entry> pairs;
    std::vector<Bucket> table;
    size_t mask;
    int find(const Key& key)const{
        size_t slot=mix(key.fingerprint)&mask;
        while(table[slot].id){
            auto& b=table[slot];auto id=b.id-1;
            // A fingerprint never substitutes for the full140-bit key.
            if(b.fingerprint==key.fingerprint&&pairs[id].key==key)return int(id);
            slot=(slot+1)&mask;
        }
        return -1;
    }
};
static uint64_t rotate(uint64_t v,int n){return (v<<n)|(v>>(64-n));}
static Key key_at(const uint64_t* p){return Key{{p[0],p[1],p[2]},p[0]^rotate(p[1],21)^rotate(p[2],43)};}
static Key add(const Key&a,const Key&b){return Key{{a.w[0]^b.w[0],a.w[1]^b.w[1],a.w[2]^b.w[2]},a.fingerprint^b.fingerprint};}
extern "C" {
void* data_lookup_create(size_t n,const uint64_t* cols,size_t m,const uint64_t* keys,const int32_t* supports){
    auto* ix=new Index();size_t capacity=1;while(capacity<m*2)capacity*=2;
    ix->table.resize(capacity);ix->mask=capacity-1;
    for(size_t j=0;j<n;j++)ix->columns.push_back(key_at(cols+3*j));
    for(size_t j=0;j<m;j++){
        Entry e{key_at(keys+3*j),{-1,-1},0};
        for(int k=0;k<2;k++)if(supports[2*j+k]>=0)e.support[e.length++]=supports[2*j+k];
        size_t slot=mix(e.key.fingerprint)&ix->mask;
        while(ix->table[slot].id)slot=(slot+1)&ix->mask;
        ix->table[slot]=Bucket{e.key.fingerprint,uint32_t(j+1)};ix->pairs.push_back(e);
    }
    return ix;
}
void data_lookup_destroy(void*p){delete static_cast<Index*>(p);}
int data_lookup_find(void*p,const uint64_t* words,int max_weight,int32_t*out){
    auto& ix=*static_cast<Index*>(p);Key target=key_at(words);
    auto emit=[&](std::vector<int32_t> values){
        std::sort(values.begin(),values.end());
        for(size_t j=0;j<values.size();j++)out[j]=values[j];
        return int(values.size());
    };
    auto support_of=[](const Entry&e){return std::vector<int32_t>(e.support,e.support+e.length);};
    int direct=ix.find(target);
    if(direct>=0)return emit(support_of(ix.pairs[direct]));
    for(size_t j=0;j<ix.columns.size();j++){
        int other=ix.find(add(target,ix.columns[j]));
        if(other>=0){
            auto support=support_of(ix.pairs[other]);support.push_back(int32_t(j));
            return emit(support);
        }
    }
    if(max_weight>=4)for(const auto& first:ix.pairs){
        int other=ix.find(add(target,first.key));
        if(other>=0){
            std::vector<int32_t> result;auto& second=ix.pairs[other];
            std::set_symmetric_difference(first.support,first.support+first.length,
                                         second.support,second.support+second.length,std::back_inserter(result));
            return emit(result);
        }
    }
    return -1;
}
}
#endif

#ifdef UNIT_native_four_x
#include <cstdint>
#include <vector>
#include <array>
#include <algorithm>
#include <queue>
struct PairX {uint64_t key;uint32_t a,b;};
struct CandidateX {double cost;std::array<uint32_t,4> ids;bool operator<(const CandidateX&o)const{return cost<o.cost;}};
static uint64_t rot(uint64_t x,int n){return (x<<n)|(x>>(64-n));}
struct NativeFourX {
 uint32_t n;std::vector<std::array<uint64_t,3>> h;std::vector<double> cost;std::vector<PairX> pairs;
 static uint64_t key(const std::array<uint64_t,3>&v){return v[0]^rot(v[1],21)^rot(v[2],43);}
 NativeFourX(uint32_t N,const uint64_t*H,const double*C):n(N),cost(C,C+N){for(uint32_t i=0;i<n;i++)h.push_back({H[3*i],H[3*i+1],H[3*i+2]});pairs.reserve(uint64_t(n)*(n-1)/2);for(uint32_t a=0;a<n;a++)for(uint32_t b=a+1;b<n;b++)pairs.push_back({key(h[a])^key(h[b]),a,b});std::sort(pairs.begin(),pairs.end(),[](auto&a,auto&b){return a.key<b.key;});}
 bool first_four(const std::array<uint64_t,3>&q,uint32_t blocked,std::array<uint32_t,4>&answer){
  auto target=key(q);
  for(auto&ab:pairs){if(ab.a==blocked||ab.b==blocked)continue;auto need=target^ab.key;if(need<ab.key)continue;auto it=std::lower_bound(pairs.begin(),pairs.end(),need,[](const PairX&p,uint64_t k){return p.key<k;});
   for(;it!=pairs.end()&&it->key==need;++it){auto a=ab.a,b=ab.b,c=it->a,d=it->b;if(c==blocked||d==blocked||a==c||a==d||b==c||b==d)continue;bool ok=true;for(int j=0;j<3;j++)if((h[a][j]^h[b][j]^h[c][j]^h[d][j])!=q[j]){ok=false;break;}if(ok){answer={a,b,c,d};return true;}}
  }return false;
 }
 uint64_t five(const uint64_t*Q,uint32_t*out,double*costout){
  std::array<uint64_t,3> q{Q[0],Q[1],Q[2]};uint32_t bit=0;size_t degree=n+1;std::vector<uint32_t> active;
  for(uint32_t j=0;j<3;j++){auto w=q[j];while(w){auto b=__builtin_ctzll(w);w&=w-1;size_t d=0;for(uint32_t g=0;g<n;g++)d+=(h[g][j]>>b)&1;if(d<degree){degree=d;bit=64*j+b;}}}
  for(uint32_t g=0;g<n;g++)if((h[g][bit/64]>>(bit%64))&1)active.push_back(g);
  std::sort(active.begin(),active.end(),[&](auto a,auto b){return cost[a]<cost[b];});
  for(auto a:active){std::array<uint64_t,3> residual{q[0]^h[a][0],q[1]^h[a][1],q[2]^h[a][2]};std::array<uint32_t,4> rest;if(first_four(residual,a,rest)){out[0]=a;double c=cost[a];for(int j=0;j<4;j++){out[j+1]=rest[j];c+=cost[rest[j]];}costout[0]=c;return 1;}}
  return 0;
 }
 uint64_t find(const uint64_t*Q,uint32_t keep,uint32_t*out,double*costout){std::array<uint64_t,3> q{Q[0],Q[1],Q[2]};auto target=key(q);std::priority_queue<CandidateX> heap;
  for(auto&ab:pairs){auto need=target^ab.key;if(need<ab.key)continue;auto it=std::lower_bound(pairs.begin(),pairs.end(),need,[](const PairX&p,uint64_t k){return p.key<k;});
   for(;it!=pairs.end()&&it->key==need;++it){auto a=ab.a,b=ab.b,c=it->a,d=it->b;if(a==c||a==d||b==c||b==d)continue;double cc=cost[a]+cost[b]+cost[c]+cost[d];if(heap.size()>=keep&&cc>heap.top().cost)continue;bool ok=true;for(int j=0;j<3;j++)if((h[a][j]^h[b][j]^h[c][j]^h[d][j])!=q[j]){ok=false;break;}if(!ok)continue;CandidateX v{cc,{a,b,c,d}};if(heap.size()<keep)heap.push(v);else if(cc<heap.top().cost){heap.pop();heap.push(v);}}
  }
  std::vector<CandidateX> result;while(!heap.empty()){result.push_back(heap.top());heap.pop();}std::sort(result.begin(),result.end(),[](auto&a,auto&b){return a.cost<b.cost;});for(size_t i=0;i<result.size();i++){costout[i]=result[i].cost;for(int j=0;j<4;j++)out[4*i+j]=result[i].ids[j];}return result.size();
 }
};
extern "C" {void* native_four_x_create(uint32_t n,const uint64_t*h,const double*c){return new NativeFourX(n,h,c);}uint64_t native_five_x_find(void*p,const uint64_t*q,uint32_t*out,double*c){return static_cast<NativeFourX*>(p)->five(q,out,c);}void native_four_x_destroy(void*p){delete static_cast<NativeFourX*>(p);}uint64_t native_four_x_find(void*p,const uint64_t*q,uint32_t keep,uint32_t*out,double*c){return static_cast<NativeFourX*>(p)->find(q,keep,out,c);}}
#endif

#ifdef UNIT_native_quotient
#include <cstdint>
#include <algorithm>
extern "C" void native_quotient(uint32_t nw,const uint8_t* present,
 const uint64_t* basis,uint64_t* word,uint64_t* result){
    std::fill(result,result+nw,0);
    for(int j=int(nw)-1;j>=0;j--){
        while(word[j]){
            unsigned bit=63-__builtin_clzll(word[j]);unsigned pivot=64*j+bit;
            if(present[pivot]){
                const uint64_t* row=basis+uint64_t(pivot)*nw;
                for(int k=0;k<=j;k++)word[k]^=row[k];
            }else{
                uint64_t mask=uint64_t(1)<<bit;result[j]|=mask;word[j]^=mask;
            }
        }
    }
}
#endif

#ifdef UNIT_native_x_mitm
#include <cstdint>
#include <vector>
#include <array>
#include <algorithm>
#include <queue>
struct P3 {uint64_t key;uint32_t a,b;};
struct C3 {double cost;std::array<uint32_t,3> ids;bool operator<(const C3&o)const{return cost<o.cost;}};
static uint64_t rol3(uint64_t x,int n){return (x<<n)|(x>>(64-n));}
struct X3 {
 uint32_t n;std::vector<std::array<uint64_t,3>> h;std::vector<double> costs;std::vector<P3> pairs;std::array<std::vector<uint32_t>,140> incident;
 static uint64_t key(const std::array<uint64_t,3>&v){return v[0]^rol3(v[1],21)^rol3(v[2],43);}
 X3(uint32_t N,const uint64_t*H,const double*C):n(N),costs(C,C+N){
  for(uint32_t g=0;g<n;g++){h.push_back({H[3*g],H[3*g+1],H[3*g+2]});for(uint32_t j=0;j<3;j++){auto x=h.back()[j];while(x){auto b=__builtin_ctzll(x);x&=x-1;if(64*j+b<140)incident[64*j+b].push_back(g);}}}
  pairs.reserve(uint64_t(n)*(n-1)/2);for(uint32_t a=0;a<n;a++)for(uint32_t b=a+1;b<n;b++)pairs.push_back({key(h[a])^key(h[b]),a,b});std::sort(pairs.begin(),pairs.end(),[](auto&a,auto&b){return a.key<b.key;});
 }
 uint32_t find(const uint64_t*Q,uint32_t keep,uint32_t*out,double*costout){
  std::array<uint64_t,3> q{Q[0],Q[1],Q[2]};auto target=key(q);uint32_t bit=0;size_t degree=n+1;
  for(uint32_t j=0;j<3;j++){auto x=q[j];while(x){auto b=__builtin_ctzll(x);x&=x-1;if(64*j+b<140&&incident[64*j+b].size()<degree){degree=incident[64*j+b].size();bit=64*j+b;}}}
  if(degree==n+1)return 0;std::priority_queue<C3> heap;
  for(auto a:incident[bit]){auto need=target^key(h[a]);auto it=std::lower_bound(pairs.begin(),pairs.end(),need,[](const P3&p,uint64_t k){return p.key<k;});
   for(;it!=pairs.end()&&it->key==need;++it){auto b=it->a,c=it->b;if(a==b||a==c)continue;double cost=costs[a]+costs[b]+costs[c];if(heap.size()>=keep&&cost>heap.top().cost)continue;bool exact=true;for(int j=0;j<3;j++)if((h[a][j]^h[b][j]^h[c][j])!=q[j]){exact=false;break;}if(!exact)continue;C3 v{cost,{a,b,c}};if(heap.size()<keep)heap.push(v);else if(cost<heap.top().cost){heap.pop();heap.push(v);}}
  }
  std::vector<C3> result;while(!heap.empty()){result.push_back(heap.top());heap.pop();}std::sort(result.begin(),result.end(),[](auto&a,auto&b){return a.cost<b.cost;});for(size_t i=0;i<result.size();i++){costout[i]=result[i].cost;for(int j=0;j<3;j++)out[3*i+j]=result[i].ids[j];}return result.size();
 }
};
extern "C" {void* x3_create(uint32_t n,const uint64_t*h,const double*c){return new X3(n,h,c);}void x3_destroy(void*p){delete static_cast<X3*>(p);}uint32_t x3_find(void*p,const uint64_t*q,uint32_t k,uint32_t*out,double*c){return static_cast<X3*>(p)->find(q,k,out,c);}}
#endif

#ifdef UNIT_pair_index
#include <cstddef>
#include <cstdint>
#include <vector>
#include <unordered_map>
#include <utility>
#include <algorithm>
#include <limits>

struct Key { uint64_t a,b; bool operator==(const Key &o) const {return a==o.a && b==o.b;} };
struct Hash {size_t operator()(const Key& k) const {return k.a ^ (k.b + 0x9e3779b97f4a7c15ULL + (k.a<<6) + (k.a>>2));}};
static uint64_t mix(uint64_t x) {x+=0x9e3779b97f4a7c15ULL;x=(x^(x>>30))*0xbf58476d1ce4e5b9ULL;x=(x^(x>>27))*0x94d049bb133111ebULL;return x^(x>>31);}
struct Index {
    uint32_t n,w;
    std::vector<uint64_t> h;
    std::vector<Key> hashes,weights;
    std::vector<std::vector<uint32_t>> incident;
    std::unordered_map<Key,std::vector<uint32_t>,Hash> buckets;
    Key fingerprint(const uint64_t* v) const {
        Key key{0,0};
        for(uint32_t j=0;j<w;j++) {auto x=v[j];while(x){auto b=__builtin_ctzll(x);x&=x-1;key.a^=weights[64*j+b].a;key.b^=weights[64*j+b].b;}}
        return key;
    }
    Index(uint32_t count,uint32_t width,const uint64_t* values):n(count),w(width),h(values,values+size_t(n)*w),incident(64*width) {
        for(uint32_t i=0;i<64*w;i++) weights.push_back({mix(i+2410176003ULL),mix(i+12410176003ULL)});
        buckets.reserve(n*2);
        for(uint32_t i=0;i<n;i++){
            Key k=fingerprint(&h[size_t(i)*w]);hashes.push_back(k);buckets[k].push_back(i);
            for(uint32_t j=0;j<w;j++){auto x=h[size_t(i)*w+j];while(x){auto b=__builtin_ctzll(x);x&=x-1;incident[64*j+b].push_back(i);}}
        }
    }
};
extern "C" {
void* pair_index_create(uint32_t n,uint32_t w,const uint64_t* v){return new Index(n,w,v);}
void pair_index_destroy(void* p){delete static_cast<Index*>(p);}
uint64_t pair_index_find(void* p,const uint64_t* target,uint32_t* out,uint64_t capacity) {
    auto &m=*static_cast<Index*>(p);auto q=m.fingerprint(target);
    uint32_t selected=0;size_t degree=std::numeric_limits<size_t>::max();
    for(uint32_t t=0;t<m.w;t++){auto x=target[t];while(x){auto b=__builtin_ctzll(x);x&=x-1;if(m.incident[64*t+b].size()<degree){degree=m.incident[64*t+b].size();selected=64*t+b;}}}
    std::vector<std::pair<uint32_t,uint32_t>> result;
    auto search=[&](uint32_t i) {
        Key k{q.a^m.hashes[i].a,q.b^m.hashes[i].b};auto it=m.buckets.find(k);if(it==m.buckets.end())return;
        for(auto j:it->second) {
            if(degree==std::numeric_limits<size_t>::max()&&j<i)continue;bool exact=true;
            for(uint32_t t=0;t<m.w;t++)if((m.h[size_t(i)*m.w+t]^m.h[size_t(j)*m.w+t])!=target[t]){exact=false;break;}
            if(!exact)continue;
            result.emplace_back(std::min(i,j),std::max(i,j));
        }
    };
    // A nonzero target has an odd parity on this row, so exactly one
    // member of every matching pair belongs to its incidence list.
    if(degree==std::numeric_limits<size_t>::max()){for(uint32_t i=0;i<m.n;i++)search(i);}
    else for(auto i:m.incident[selected])search(i);
    std::sort(result.begin(),result.end());
    for(size_t i=0;i<std::min<uint64_t>(capacity,result.size());i++){out[2*i]=result[i].first;out[2*i+1]=result[i].second;}
    return result.size();
}
}
#endif

#ifdef UNIT_stern_native
#include <algorithm>
#include <cstdint>
#include <unordered_map>
#include <vector>
#include <cmath>
struct V {uint64_t a,b,c;};
static V xo(V a,V b){return {a.a^b.a,a.b^b.b,a.c^b.c};}
static int wt(V a){return __builtin_popcountll(a.a)+__builtin_popcountll(a.b)+__builtin_popcountll(a.c);}
struct Pair {V v;uint32_t i,j;};
extern "C" {
// Match up to two nonpivot columns in each half; remaining errors are pivots.
// All output indices refer to the caller's permuted column order.
uint32_t native_stern(uint32_t n,uint32_t r,uint32_t split_bits,uint32_t max_total,
 const uint64_t* values,const uint32_t* pivots,const uint8_t* pivot_mark,
 const uint64_t* target,const double* costs,uint32_t* output,double* best_cost){
    std::vector<uint32_t> free;
    for(uint32_t j=0;j<n;j++)if(!pivot_mark[j])free.push_back(j);
    uint32_t half=free.size()/2,mask=(1U<<split_bits)-1;
    auto val=[&](uint32_t i){return V{values[3*i],values[3*i+1],values[3*i+2]};};
    std::unordered_map<uint32_t,std::vector<Pair>> bins;bins.reserve(1U<<std::min(split_bits,20U));
    auto add=[&](V v,uint32_t i,uint32_t j){bins[v.a&mask].push_back({v,i,j});};
    const uint32_t none=UINT32_MAX;
    add({0,0,0},none,none);
    for(uint32_t a=0;a<half;a++){
        uint32_t i=free[a];add(val(i),i,none);
        for(uint32_t b=a+1;b<half;b++){uint32_t j=free[b];add(xo(val(i),val(j)),i,j);}
    }
    V rhs{target[0],target[1],target[2]};uint32_t best_n=0;
    auto search=[&](V right,uint32_t a,uint32_t b){
        V wanted=xo(rhs,right);auto found=bins.find(wanted.a&mask);if(found==bins.end())return;
        for(const Pair &left:found->second){
            V residue=xo(wanted,left.v);uint32_t non=(a!=none)+(b!=none)+(left.i!=none)+(left.j!=none);
            if(non+wt(residue)>max_total)continue;
            uint32_t chosen[192];uint32_t count=0;double score=0;
            for(uint32_t i:{a,b,left.i,left.j})if(i!=none){chosen[count++]=i;score+=costs[i];}
            uint64_t words[3]={residue.a,residue.b,residue.c};
            for(uint32_t k=0;k<3;k++){auto w=words[k];while(w){uint32_t bit=__builtin_ctzll(w);w&=w-1;uint32_t i=pivots[64*k+bit];chosen[count++]=i;score+=costs[i];}}
            if(score<*best_cost-1e-9){*best_cost=score;best_n=count;std::copy(chosen,chosen+count,output);}
        }
    };
    search({0,0,0},none,none);
    for(uint32_t a=half;a<free.size();a++){
        uint32_t i=free[a];search(val(i),i,none);
        for(uint32_t b=a+1;b<free.size();b++){uint32_t j=free[b];search(xo(val(i),val(j)),i,j);}
    }
    return best_n;
}
}
#endif
