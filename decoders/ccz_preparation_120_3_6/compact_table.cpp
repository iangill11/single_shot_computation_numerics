// Exact grouped, memory-mapped phase table. No fingerprints or approximate hits.
#include <array>
#include <cstdint>
#include <cstring>
#include <stdexcept>
#include <string>
#include <unordered_map>
#include <vector>
#include <sys/mman.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <unistd.h>
using K=std::array<uint64_t,2>;
struct Hash{size_t operator()(const K&k)const{return k[0]^(k[1]+0x9e3779b97f4a7c15ULL+(k[0]<<6)+(k[0]>>2));}};
uint64_t word(const unsigned char*p){uint64_t x;std::memcpy(&x,p,8);return x;}
struct Group{K flag;uint64_t begin,end;};
struct Map{int fd=-1;size_t size=0;const unsigned char*mem=nullptr;const unsigned char*data=nullptr;uint64_t count=0;unsigned bits=0;std::vector<Group>groups;std::unordered_map<K,size_t,Hash>byflag;~Map(){if(mem)munmap((void*)mem,size);if(fd>=0)close(fd);}};
static std::string error;
extern "C" const char* finite_error(){return error.c_str();}
extern "C" void* finite_open(const char*path){Map*p=new Map;try{p->fd=open(path,O_RDONLY);if(p->fd<0)throw std::runtime_error("open");struct stat st;if(fstat(p->fd,&st))throw std::runtime_error("stat");p->size=st.st_size;if(p->size<32)throw std::runtime_error("header");auto m=mmap(nullptr,p->size,PROT_READ,MAP_PRIVATE,p->fd,0);if(m==MAP_FAILED)throw std::runtime_error("mmap");p->mem=(const unsigned char*)m;
if(std::memcmp(p->mem,"SPZMAP01",8))throw std::runtime_error("magic");p->count=word(p->mem+8);auto ng=word(p->mem+16);uint32_t bits,record;std::memcpy(&bits,p->mem+24,4);std::memcpy(&record,p->mem+28,4);p->bits=bits;if(!(bits>64&&bits<128&&record==17&&ng<=(p->size-32)/32&&p->count<=(p->size-32-32*ng)/17&&32+32*ng+17*p->count==p->size))throw std::runtime_error("dimensions");p->data=p->mem+32+ng*32;uint64_t end=0;
for(uint64_t j=0;j<ng;j++){auto g=p->mem+32+j*32;Group a{{word(g),word(g+8)},word(g+16),word(g+24)};if(a.begin!=end||a.end<a.begin||a.end>p->count||!p->byflag.emplace(a.flag,j).second)throw std::runtime_error("groups");end=a.end;p->groups.push_back(a);}if(end!=p->count)throw std::runtime_error("group_end");return p;
}catch(const std::exception&e){error=e.what();delete p;return nullptr;}}
extern "C" void finite_close(void*ptr){delete static_cast<Map*>(ptr);}
extern "C" int finite_get(void*ptr,const uint64_t*q){auto&p=*static_cast<Map*>(ptr);unsigned s=p.bits-64;uint64_t mask=(1ULL<<s)-1;K phase{q[0],q[1]&mask};if(q[3]>>s)return -1;K flag{(q[1]>>s)|(q[2]<<(64-s)),(q[2]>>s)|(q[3]<<(64-s))};auto it=p.byflag.find(flag);if(it==p.byflag.end())return -1;auto g=p.groups[it->second];uint64_t l=g.begin,r=g.end;
while(l<r){auto m=l+(r-l)/2;auto v=p.data+17*m;uint64_t lo=word(v),hi=word(v+8);if(hi<phase[1]||(hi==phase[1]&&lo<phase[0]))l=m+1;else r=m;}if(l==g.end)return -1;auto v=p.data+17*l;return word(v)==phase[0]&&word(v+8)==phase[1]?v[16]:-1;}
// Write each full key followed by its grade byte.
extern "C" int finite_export(void*ptr,uint64_t begin,uint64_t count,unsigned char*out){auto&p=*static_cast<Map*>(ptr);if(begin>p.count||count>p.count-begin)return -1;size_t g=0;while(g<p.groups.size()&&p.groups[g].end<=begin)g++;unsigned s=p.bits-64;
for(uint64_t j=0;j<count;j++){auto i=begin+j;while(g<p.groups.size()&&i>=p.groups[g].end)g++;if(g==p.groups.size())return -1;auto v=p.data+17*i;auto f=p.groups[g].flag;std::array<uint64_t,4>key{word(v),word(v+8)|(f[0]<<s),(f[0]>>(64-s))|(f[1]<<s),f[1]>>(64-s)};std::memcpy(out+33*j,key.data(),32);out[33*j+32]=v[16];}return 0;}
extern "C" int finite_sorted(void*ptr){auto&p=*static_cast<Map*>(ptr);for(auto g:p.groups){K prev{};bool first=true;for(auto j=g.begin;j<g.end;j++){auto v=p.data+17*j;K key{word(v),word(v+8)};if((key[1]>>(p.bits-64))||v[16]>7||(!first&&(key[1]<prev[1]||(key[1]==prev[1]&&key[0]<=prev[0]))))return -1;first=false;prev=key;}}return 0;}
