// Search lookup entries in input order.
#include <array>
#include <cstdint>
#include <vector>
#include <unordered_map>
using Key=std::array<uint64_t,4>;
struct Hash {size_t operator()(const Key&k)const{uint64_t h=0;for(auto x:k){x^=x>>30;x*=0xbf58476d1ce4e5b9ULL;x^=x>>27;x*=0x94d049bb133111ebULL;x^=x>>31;h^=x+0x9e3779b97f4a7c15ULL+(h<<6)+(h>>2);}return h;}};
struct Index{int syndrome_bits;int max_flag_weight=0;bool balanced=false;std::vector<Key>keys;std::vector<uint8_t>grades;std::unordered_map<Key,uint8_t,Hash>map;std::unordered_map<Key,std::vector<uint32_t>,Hash>flags;};
Key flags(const Key&k,int bits){Key f{};for(int i=bits;i<256;i++)if((k[i/64]>>(i%64))&1)f[i/64]|=1ULL<<(i%64);return f;}
int weight(const Key&k){int w=0;for(auto x:k)w+=__builtin_popcountll(x);return w;}
extern "C" void* create_index(uint64_t n,const uint64_t*keys,const uint8_t*grades,int bits){auto*p=new Index;p->syndrome_bits=bits;p->map.reserve(n*1.3);for(uint64_t i=0;i<n;i++){Key k;for(int j=0;j<4;j++)k[j]=keys[4*i+j];p->keys.push_back(k);p->grades.push_back(grades[i]);p->map[k]=grades[i];if(bits){auto f=flags(k,bits);p->max_flag_weight=std::max(p->max_flag_weight,weight(f));p->flags[f].push_back(i);}}return p;}
extern "C" int enable_balanced(void*raw){auto&p=*static_cast<Index*>(raw);if(p.max_flag_weight>2)return -1;p.balanced=true;return 0;}
extern "C" void destroy_index(void*raw){delete static_cast<Index*>(raw);}
extern "C" int lookup(void*raw,const uint64_t*query,bool direct){auto&p=*static_cast<Index*>(raw);Key q;for(int j=0;j<4;j++)q[j]=query[j];if(direct){auto it=p.map.find(q);if(it!=p.map.end())return it->second;}
if(p.syndrome_bits){auto f=flags(q,p.syndrome_bits);int w=weight(f);
// primitive faults. With <=2 observed flags, any four primitives (each with
// <=1 flag) regroup into a zero-flag pair and a pair with exactly f.
// Thus the restricted family has the same existence and unique grade.
if(p.balanced && w<=2){Key z{};auto zero=p.flags.find(z),same=p.flags.find(f);if(zero==p.flags.end()||same==p.flags.end())return -1;auto&ids=zero->second.size()<=same->second.size()?zero->second:same->second;
for(auto i:ids){Key r;for(int j=0;j<4;j++)r[j]=q[j]^p.keys[i][j];auto it=p.map.find(r);if(it!=p.map.end())return p.grades[i]^it->second;}return -1;}
int m=p.max_flag_weight;if(w>2*m)return -1;if(w>=2*m-1){
// If the query has >=2*m-1 flags and each packet has at most m,
// two matching packets cannot cancel a flag outside the query. Enumerate only compatible buckets,
// breaking ties by the smallest input index.
uint64_t best=p.keys.size();int answer=-1;
for(const auto&bucket:p.flags){bool subset=true;for(int j=0;j<4;j++)subset&=!(bucket.first[j]&~f[j]);if(!subset||weight(bucket.first)<w-m)continue;
for(auto i:bucket.second){if(i>=best)break;Key r;for(int j=0;j<4;j++)r[j]=q[j]^p.keys[i][j];auto it=p.map.find(r);if(it!=p.map.end()){best=i;answer=p.grades[i]^it->second;break;}}}return answer;}}
for(uint64_t i=0;i<p.keys.size();i++){Key r;for(int j=0;j<4;j++)r[j]=q[j]^p.keys[i][j];auto it=p.map.find(r);if(it!=p.map.end())return p.grades[i]^it->second;}return -1;}
