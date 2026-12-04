// Runtime preparation/public widths; latent h63,beta17,lx3,lz3.
#include <cstdint>
#include <cstddef>
#include <vector>
#include <unordered_map>
#include <algorithm>
#include <queue>
#include <limits>
#include <cmath>
#include <array>

struct Key {uint64_t a,b; bool operator==(const Key&o)const{return a==o.a&&b==o.b;}};
struct Hash {size_t operator()(const Key&k)const{return k.a^(k.b+0x9e3779b97f4a7c15ULL+(k.a<<6)+(k.a>>2));}};
static uint64_t mix(uint64_t x){x+=0x9e3779b97f4a7c15ULL;x=(x^(x>>30))*0xbf58476d1ce4e5b9ULL;x=(x^(x>>27))*0x94d049bb133111ebULL;return x^(x>>31);}
struct Candidate {double cost;uint32_t a,b,c;bool operator<(const Candidate&o)const{return cost<o.cost;}};
struct PairSum {uint64_t key;uint32_t a,b;};
struct TripleSum {uint64_t key;uint32_t a,b,c;};
struct Index {
 uint32_t n,w,prep_bits,prep_words;uint64_t prep_last; std::vector<uint64_t> h,tags;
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
 Key fingerprint(const uint64_t*v)const{
  Key k{0,0};for(uint32_t j=0;j<w;j++){auto x=v[j];while(x){auto b=__builtin_ctzll(x);x&=x-1;k.a^=weights[64*j+b].a;k.b^=weights[64*j+b].b;}}return k;
 }
 Index(uint32_t count,uint32_t width,uint32_t prep,const uint64_t*values,const uint64_t*ts,const double*cs):
  n(count),w(width),prep_bits(prep),prep_words((prep+63)/64),prep_last(prep%64?((1ULL<<(prep%64))-1):~0ULL),h(values,values+size_t(n)*w),tags(ts,ts+size_t(n)*5),costs(cs,cs+n),incident(64*w){
  for(uint32_t i=0;i<64*w;i++)weights.push_back({mix(i+2410176101ULL),mix(i+12410176101ULL)});
  buckets.reserve(2*n);
  for(uint32_t i=0;i<n;i++){
   auto k=fingerprint(&h[size_t(i)*w]);hashes.push_back(k);buckets[k].push_back(i);
   for(uint32_t j=0;j<w;j++){auto x=h[size_t(i)*w+j];while(x){auto b=__builtin_ctzll(x);x&=x-1;incident[64*j+b].push_back(i);}}
  }
  std::unordered_map<Key,std::vector<uint32_t>,Hash> pp;
  auto same_prep=[&](uint32_t a,uint32_t b){
   for(uint32_t j=0;j<prep_words;j++){uint64_t mask=j==prep_words-1?prep_last:~0ULL;
    if((h[size_t(a)*w+j]&mask)!=(h[size_t(b)*w+j]&mask))return false;}return true;
  };
  for(uint32_t i=0;i<n;i++){
   std::vector<uint64_t> v(w,0);bool zero=true;
   for(uint32_t j=0;j<prep_words;j++){v[j]=h[size_t(i)*w+j]&(j==prep_words-1?prep_last:~0ULL);zero=zero&&!v[j];}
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
     for(uint32_t j=0;j<prep_words;j++){uint64_t mask=j==prep_words-1?prep_last:~0ULL;
      if((h[size_t(prep_representatives[a])*w+j]^h[size_t(prep_representatives[b])*w+j]^h[size_t(prep_representatives[c])*w+j])&mask){exact=false;break;}}
     if(exact)prep_triangles.push_back({a,b,c});
    }
   }
  }
 }
 bool phase_possible(uint32_t a,uint32_t b,uint32_t c)const{
  return true; // Exact candidate/Born check handles public-meta-dependent beta shift.

  uint64_t s0=tags[5*a]^tags[5*b]^tags[5*c];
  uint64_t s1=tags[5*a+1]^tags[5*b+1]^tags[5*c+1];
  if(s0&((1ULL<<63)-1))return true;
  uint64_t beta=(s0>>63)|(s1<<1);
  return !(beta&((1ULL<<14)-1));
 }
};
extern "C" {
void* ml_index_create(uint32_t n,uint32_t w,uint32_t prep,const uint64_t*h,const uint64_t*t,const double*c){return new Index(n,w,prep,h,t,c);}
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
  if(m.phase_possible(a,b,c))m.triangle_sums.push_back({m.hashes[a].a^m.hashes[b].a^m.hashes[c].a,a,b,c});
 }
 std::sort(m.triangle_sums.begin(),m.triangle_sums.end(),[](auto&a,auto&b){return a.key<b.key;});
 m.fast_ready=true;return true;
}
uint64_t ml_search_two(void*p,const uint64_t*q,uint32_t*out,uint64_t capacity){
 auto&m=*static_cast<Index*>(p);auto key=m.fingerprint(q);uint64_t count=0;
 for(uint32_t j=0;j<m.prep_words;j++)if(q[j]&(j==m.prep_words-1?m.prep_last:~0ULL))return UINT64_MAX;
 auto emit=[&](uint32_t a,uint32_t b){
  for(uint32_t j=0;j<m.w;j++)if((m.h[size_t(a)*m.w+j]^m.h[size_t(b)*m.w+j])!=q[j])return;
  if(count<capacity){out[2*count]=a;out[2*count+1]=b;}count++;
 };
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
 // The preparation detector prefix is known zero for admitted records.
 for(uint32_t j=0;j<m.prep_words;j++)if(q[j]&(j==m.prep_words-1?m.prep_last:~0ULL)){stats[0]=-1;return 0;}
 uint32_t bit=0;size_t degree=std::numeric_limits<size_t>::max();
 for(uint32_t j=0;j<m.w;j++){auto x=q[j];while(x){auto b=__builtin_ctzll(x);x&=x-1;size_t d=0;
  for(auto i:m.incident[64*j+b])if(m.prep_id[i]==m.zero_prep)d++;
  if(d<degree){degree=d;bit=64*j+b;}}}
 if(degree!=std::numeric_limits<size_t>::max()){
  for(auto a:m.incident[bit]){if(m.prep_id[a]!=m.zero_prep)continue;
   auto ka=Key{key.a^m.hashes[a].a,key.b^m.hashes[a].b};
   if(m.fast_ready){
    auto it=std::lower_bound(m.zero_pairs.begin(),m.zero_pairs.end(),ka.a,[](auto&v,uint64_t k){return v.key<k;});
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
  auto it=std::lower_bound(m.triangle_sums.begin(),m.triangle_sums.end(),key.a,[](auto&v,uint64_t k){return v.key<k;});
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

// Exact four-response search. At each nonzero syndrome choose an odd-support
// bit and its least-index incident selected response. Full vector equality
// verifies every hash hit; the canonical minima remove duplicate histories.
struct Candidate4 {double cost;uint32_t a,b,c,d;bool operator<(const Candidate4&o)const{return cost<o.cost;}};
extern "C" uint64_t ml_search_four(void*p,const uint64_t*q,double cap,uint32_t keep,uint32_t*out,double*lower,double*stats){
 auto&m=*static_cast<Index*>(p);std::priority_queue<Candidate4> heap;uint64_t matches=0;double dropped=INFINITY;
 auto bit_at=[&](uint32_t a,uint32_t bit){return (m.h[size_t(a)*m.w+bit/64]>>(bit%64))&1ULL;};
 auto select=[&](const std::vector<uint64_t>&v){uint32_t bit=UINT32_MAX;size_t degree=SIZE_MAX;
  for(uint32_t j=0;j<m.w;j++){auto x=v[j];while(x){auto b=__builtin_ctzll(x);x&=x-1;auto k=64*j+b;if(m.incident[k].size()<degree){degree=m.incident[k].size();bit=k;}}}return bit;};
 auto emit=[&](uint32_t a,uint32_t b,uint32_t c,uint32_t d,uint32_t bit0,uint32_t bit1){
  if(a==b||a==c||a==d||b==c||b==d||c==d)return;
  if(bit0==UINT32_MAX&&(b<a||c<a||d<a))return;
  if(bit1==UINT32_MAX&&(c<b||d<b))return;
  if(bit0!=UINT32_MAX&&((b<a&&bit_at(b,bit0))||(c<a&&bit_at(c,bit0))||(d<a&&bit_at(d,bit0))))return;
  if(bit1!=UINT32_MAX&&((c<b&&bit_at(c,bit1))||(d<b&&bit_at(d,bit1))))return;
  double cost=m.costs[a]+m.costs[b]+m.costs[c]+m.costs[d];if(cost>cap)return;
  for(uint32_t j=0;j<m.w;j++)if((m.h[size_t(a)*m.w+j]^m.h[size_t(b)*m.w+j]^m.h[size_t(c)*m.w+j]^m.h[size_t(d)*m.w+j])!=q[j])return;
  matches++;Candidate4 x{cost,a,b,c,d};
  if(heap.size()<keep)heap.push(x);else if(cost<heap.top().cost){dropped=std::min(dropped,heap.top().cost);heap.pop();heap.push(x);}else dropped=std::min(dropped,cost);
 };
 std::vector<uint64_t> start(q,q+m.w),v(m.w),r(m.w);auto bit0=select(start);
 std::vector<uint32_t> every; if(bit0==UINT32_MAX){every.resize(m.n);for(uint32_t i=0;i<m.n;i++)every[i]=i;}
 const auto& first=bit0==UINT32_MAX?every:m.incident[bit0];
 for(auto a:first){if(m.costs[a]>cap)continue;for(uint32_t j=0;j<m.w;j++)v[j]=q[j]^m.h[size_t(a)*m.w+j];auto bit1=select(v);
  if(bit1==UINT32_MAX&&every.empty()){every.resize(m.n);for(uint32_t i=0;i<m.n;i++)every[i]=i;}
  const auto& second=bit1==UINT32_MAX?every:m.incident[bit1];
  for(auto b:second){if(a==b||(bit0!=UINT32_MAX&&b<a&&bit_at(b,bit0))||m.costs[a]+m.costs[b]>cap)continue;
   for(uint32_t j=0;j<m.w;j++)r[j]=v[j]^m.h[size_t(b)*m.w+j];auto bit2=select(r);auto key=m.fingerprint(r.data());
   if(bit2!=UINT32_MAX){for(auto c:m.incident[bit2]){if(c==a||c==b||m.costs[a]+m.costs[b]+m.costs[c]>cap)continue;
     Key need{key.a^m.hashes[c].a,key.b^m.hashes[c].b};auto it=m.buckets.find(need);if(it==m.buckets.end())continue;
     for(auto d:it->second)emit(a,b,c,d,bit0,bit1);}}
   else {for(uint32_t c=0;c<m.n;c++){if(c==a||c==b)continue;auto it=m.buckets.find(m.hashes[c]);if(it==m.buckets.end())continue;
     for(auto d:it->second)if(d>c)emit(a,b,c,d,bit0,bit1);}}
  }
 }
 std::vector<Candidate4> result;while(!heap.empty()){result.push_back(heap.top());heap.pop();}std::reverse(result.begin(),result.end());
 for(size_t j=0;j<result.size();j++){out[4*j]=result[j].a;out[4*j+1]=result[j].b;out[4*j+2]=result[j].c;out[4*j+3]=result[j].d;lower[j]=result[j].cost;}
 stats[0]=matches;stats[1]=result.size();stats[2]=dropped;return result.size();
}

// Bounded local replacement: generic public syndrome, at most two responses.
extern "C" uint64_t ml_local_pairs(void*p,const uint64_t*q,double cap,uint32_t keep,uint32_t*out,double*lower){
 auto&m=*static_cast<Index*>(p);auto key=m.fingerprint(q);
 std::priority_queue<Candidate> heap;
 for(uint32_t a=0;a<m.n;a++){
  if(m.costs[a]>cap)continue;Key need{key.a^m.hashes[a].a,key.b^m.hashes[a].b};auto it=m.buckets.find(need);if(it==m.buckets.end())continue;
  for(auto b:it->second){if(b<=a)continue;double cost=m.costs[a]+m.costs[b];if(cost>cap)continue;
   bool exact=true;for(uint32_t j=0;j<m.w;j++)if((m.h[size_t(a)*m.w+j]^m.h[size_t(b)*m.w+j])!=q[j]){exact=false;break;}
   if(!exact)continue;Candidate x{cost,a,b,0};if(heap.size()<keep)heap.push(x);else if(cost<heap.top().cost){heap.pop();heap.push(x);}
  }
 }
 std::vector<Candidate> result;while(!heap.empty()){result.push_back(heap.top());heap.pop();}std::reverse(result.begin(),result.end());
 for(size_t i=0;i<result.size();i++){out[2*i]=result[i].a;out[2*i+1]=result[i].b;lower[i]=result[i].cost;}return result.size();
}

#include <functional>
struct Candidate5 {double cost;std::array<uint32_t,5> ids;bool operator<(const Candidate5&o)const{return cost<o.cost;}};
