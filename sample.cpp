#include <algorithm>
#include <cmath>
#include <cstdint>
#include <vector>
struct Location {double p;uint32_t labels;std::vector<uint64_t> effects;};
struct Sampler {
 uint32_t w,global_w;std::vector<uint32_t> bits;std::vector<Location> rows;uint64_t state;
 uint64_t next(){uint64_t z=(state+=0x9e3779b97f4a7c15ULL);z=(z^(z>>30))*0xbf58476d1ce4e5b9ULL;z=(z^(z>>27))*0x94d049bb133111ebULL;return z^(z>>31);}
 uint32_t mask(uint32_t n){uint64_t limit=UINT64_MAX-UINT64_MAX%n,x;do{x=next();}while(x>=limit);return 1+x%n;}
 Sampler(uint32_t n,uint32_t width,const double*p,const uint32_t*k,const uint64_t*atoms,uint64_t seed):global_w(width),state(seed){
  std::vector<uint64_t> support(width,0);
  for(uint32_t i=0;i<n;i++)for(uint32_t b=0;b<k[i];b++)for(uint32_t j=0;j<width;j++)support[j]|=atoms[(size_t(i)*4+b)*width+j];
  for(uint32_t j=0;j<width;j++)for(auto v=support[j];v;v&=v-1)bits.push_back(j*64+__builtin_ctzll(v));
  w=std::max(1U,uint32_t((bits.size()+63)/64));
  for(uint32_t i=0;i<n;i++){
   Location l;l.p=p[i];l.labels=(1U<<k[i])-1;l.effects.resize((l.labels+1)*w);
   for(uint32_t m=1;m<=l.labels;m++)for(uint32_t t=0;t<bits.size();t++){
    uint64_t bit=0;auto g=bits[t];
    for(uint32_t b=0;b<k[i];b++)if((m>>b)&1)bit^=(atoms[(size_t(i)*4+b)*width+g/64]>>(g%64))&1;
    l.effects[size_t(m)*w+t/64]|=bit<<(t%64);
   }rows.push_back(std::move(l));
  }
 }
 std::vector<uint64_t> packmask(const uint64_t*mask)const{
  std::vector<uint64_t> result(w,0);
  for(uint32_t t=0;t<bits.size();t++){auto g=bits[t];result[t/64]|=((mask[g/64]>>(g%64))&1)<<(t%64);}return result;
 }
 void scatter(uint64_t*dest,const uint64_t*packed)const{
  for(uint32_t j=0;j<w;j++)for(auto v=packed[j];v;v&=v-1){auto g=bits[j*64+__builtin_ctzll(v)];dest[g/64]^=uint64_t(1)<<(g%64);}
 }
};
static void sample(Sampler&s,uint64_t n,uint64_t*out,uint32_t*nf){
 std::fill(out,out+size_t(n)*s.w,0);std::fill(nf,nf+n,0);
 for(auto&l:s.rows){if(l.p<=0)continue;
  double logp=std::log1p(-l.p);uint64_t pos=0;
  while(pos<n){double u=(double(s.next()>>11)+.5)*0x1p-53;double gap=std::floor(std::log(u)/logp);if(gap>=double(n-pos))break;pos+=uint64_t(gap);auto m=s.mask(l.labels);auto*effect=&l.effects[size_t(m)*s.w];
   for(uint32_t j=0;j<s.w;j++)out[size_t(pos)*s.w+j]^=effect[j];nf[pos]++;pos++;
  }
 }
}
extern "C" void* sampler_create(uint32_t n,uint32_t w,const double*p,const uint32_t*k,const uint64_t*a,uint64_t seed){return new Sampler(n,w,p,k,a,seed);}
extern "C" void sampler_destroy(void*p){delete static_cast<Sampler*>(p);}
extern "C" uint64_t sampler_state(void*p){return static_cast<Sampler*>(p)->state;}
extern "C" void sampler_restore(void*p,uint64_t state){static_cast<Sampler*>(p)->state=state;}
extern "C" void sampler_draw(void*p,uint64_t n,uint64_t*out,uint32_t*nf){
 auto&s=*static_cast<Sampler*>(p);std::vector<uint64_t> values(size_t(n)*s.w);sample(s,n,values.data(),nf);std::fill(out,out+size_t(n)*s.global_w,0);
 for(uint64_t j=0;j<n;j++)s.scatter(out+j*s.global_w,values.data()+j*s.w);
}
extern "C" uint64_t factory_sample(void*const*stages,uint32_t ncells,uint32_t nr,uint64_t n,uint32_t w,const uint64_t*masks,uint64_t*out,uint32_t*nf,uint64_t*counts){
 std::vector<uint64_t> source(size_t(n)*w,0);std::vector<uint32_t> faults(n,0);
 auto selected=[&](Sampler*s,uint64_t size,const uint64_t*global_mask,std::vector<uint64_t>&result,std::vector<uint32_t>&f){
  auto mask=s->packmask(global_mask);result.assign(size_t(size)*s->w,0);f.assign(size,0);
  std::vector<uint64_t> active(size);for(uint64_t j=0;j<size;j++)active[j]=j;uint64_t attempts=0;
  while(!active.empty()){
   auto count=active.size();std::vector<uint64_t> values(count*s->w);std::vector<uint32_t> ff(count);sample(*s,count,values.data(),ff.data());attempts+=count;std::vector<uint64_t> remain;
   for(uint64_t j=0;j<count;j++){
    bool bad=false;for(uint32_t k=0;k<s->w;k++)bad|=bool(values[j*s->w+k]&mask[k]);if(bad){remain.push_back(active[j]);continue;}
    auto pos=active[j];for(uint32_t k=0;k<s->w;k++)result[pos*s->w+k]=values[j*s->w+k];f[pos]=ff[j];
   }active.swap(remain);
  }return attempts;
 };
 for(uint32_t cell=0;cell<ncells;cell++){
  auto*s=static_cast<Sampler*>(stages[cell]);std::vector<uint64_t> values;std::vector<uint32_t> ff;counts[cell]=selected(s,n,masks+size_t(cell)*w,values,ff);
  for(uint64_t j=0;j<n;j++){s->scatter(&source[j*w],&values[j*s->w]);faults[j]+=ff[j];}
 }
 auto*outer=static_cast<Sampler*>(stages[ncells]);std::vector<uint64_t> ov(size_t(n)*outer->w);std::vector<uint32_t> of(n);sample(*outer,n,ov.data(),of.data());std::vector<uint64_t> live;
 for(uint64_t j=0;j<n;j++){
  outer->scatter(&source[j*w],&ov[j*outer->w]);faults[j]+=of[j];bool bad=false;
  for(uint32_t k=0;k<w;k++)bad|=bool(source[j*w+k]&masks[size_t(ncells)*w+k]);if(!bad)live.push_back(j);
 }
 auto m=live.size();counts[ncells]=n;counts[ncells+1]=m;
 for(size_t j=0;j<m;j++){for(uint32_t k=0;k<w;k++)out[j*w+k]=source[live[j]*w+k];nf[j]=faults[live[j]];}
 for(uint32_t b=0;b<nr;b++){
  auto*s=static_cast<Sampler*>(stages[ncells+1+b]);std::vector<uint64_t> values;std::vector<uint32_t> ff;counts[ncells+2+2*b]=selected(s,m,masks+size_t(ncells+1+b)*w,values,ff);counts[ncells+3+2*b]=m;
  for(size_t j=0;j<m;j++){s->scatter(&out[j*w],&values[j*s->w]);nf[j]+=ff[j];}
 }
 auto*tail=static_cast<Sampler*>(stages[ncells+1+nr]);std::vector<uint64_t> tv(m*tail->w);std::vector<uint32_t> tf(m);sample(*tail,m,tv.data(),tf.data());
 for(size_t j=0;j<m;j++){tail->scatter(&out[j*w],&tv[j*tail->w]);nf[j]+=tf[j];}counts[ncells+2+2*nr]=m;return m;
}
