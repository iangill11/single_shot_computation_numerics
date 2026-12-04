#include <algorithm>
#include <array>
#include <cstdint>
#include <limits>
#include <stdexcept>
#include <string>
#include <unordered_map>
#include <vector>

// The 25 time slices contain the same 340 checks. The 8,160 vertical
// measurement columns have zero logical action, one for every adjacent pair.
namespace {
constexpr int Space = 340, Slices = 25, Checks = Space*Slices;
constexpr int Words = (Checks+31)/32, MaxEdits = 20;
using Spatial = std::array<uint64_t,(Space+63)/64>;
using Lines = std::array<uint32_t,Space>;
using Edits = std::array<int,MaxEdits>;

int weight(uint32_t a) {return __builtin_popcount(a);}
uint64_t mix(uint64_t x) {
    x += 0x9e3779b97f4a7c15ULL;
    x = (x^(x>>30))*0xbf58476d1ce4e5b9ULL;
    x = (x^(x>>27))*0x94d049bb133111ebULL;
    return x^(x>>31);
}

struct Change {int line; uint32_t mask;};
struct Column {
    std::vector<Change> changes;
    uint64_t logical=0;
    int lo=Slices, hi=-1;
};
struct Group { Spatial signature{}; uint64_t hash=0, logical=0; std::vector<int> columns; };
struct Model {
    std::vector<int> ptr,rows;
    std::vector<Column> columns;
    std::vector<Group> groups;
    std::unordered_map<uint64_t,int> by_hash;
    std::array<std::vector<int>,Space> by_line;
    std::array<int,Space*(Slices-1)> vertical{};
    Model(int n,const int* hp,const int* hr,const int* lp,const int* lr):
        ptr(hp,hp+n+1),rows(hr,hr+hp[n]),columns(n) {
        vertical.fill(-1);
        for (int v=0;v<n;v++) {
            auto &col=columns[v];
            for (int e=lp[v];e<lp[v+1];e++) col.logical ^= uint64_t(1)<<lr[e];
            Spatial signature{}; uint64_t hash=0;
            for (int e=hp[v];e<hp[v+1];e++) {
                int row=hr[e], t=row/Space, j=row%Space;
                col.lo=std::min(col.lo,t); col.hi=std::max(col.hi,t);
                signature[j/64]^=uint64_t(1)<<(j%64); hash^=mix(j);
                uint32_t suffix=(uint32_t(1)<<(Slices-1))-(uint32_t(1)<<t);
                if (suffix) col.changes.push_back({j,suffix});
            }
            if (signature==Spatial{}) {
                if (hp[v+1]-hp[v]!=2 || hr[hp[v]+1]-hr[hp[v]]!=Space ||
                    col.logical || vertical[hr[hp[v]]]!=-1)
                    throw std::runtime_error("unexpected measurement column");
                vertical[hr[hp[v]]]=v;
                continue;
            }
            auto result=by_hash.emplace(hash,int(groups.size()));
            if (result.second) {
                groups.push_back({signature,hash,col.logical,{}});
                for (int j=0;j<Space;j++) if ((signature[j/64]>>(j%64))&1)
                    by_line[j].push_back(result.first->second);
            }
            auto &g=groups[result.first->second];
            if (g.signature!=signature || g.logical!=col.logical)
                throw std::runtime_error("nonunique spatial group or logical action");
            g.columns.push_back(v);
        }
        if (std::find(vertical.begin(),vertical.end(),-1)!=vertical.end())
            throw std::runtime_error("incomplete measurement lines");
    }
};

struct Solution {
    int cost=MaxEdits+1;
    uint64_t logical=0;
    Edits edits{};
    bool ambiguous=false;
};

struct Segment {
    const Model& model;
    Lines lines{}; Spatial spatial{};
    uint64_t hash=0;
    int vertical_cost=0,lo=Slices,hi=-1,first=-1;
    Segment(const Model& m,const std::vector<int>& defects,int start,int end):model(m) {
        for (int i=start;i<end;i++) {
            int r=defects[i],t=r/Space,j=r%Space;
            lines[j]^=(uint32_t(1)<<(Slices-1))-(uint32_t(1)<<t);
            spatial[j/64]^=uint64_t(1)<<(j%64);
            hash^=mix(j);lo=std::min(lo,t);hi=std::max(hi,t);
        }
        for (uint32_t line:lines) vertical_cost+=weight(line);
        for (int j=0;j<int(spatial.size());j++) if (spatial[j]) {
            first=64*j+__builtin_ctzll(spatial[j]);break;
        }
    }
    int toggle(int v,int previous) {
        for (const auto& change:model.columns[v].changes) {
            auto &value=lines[change.line];
            previous-=weight(value);
            value^=change.mask;
            previous+=weight(value);
        }
        return previous;
    }
    void consider(Solution& best,int count,int v,int w,int limit) {
        int cost=count+(v>=0)+(w>=0);
        if (cost>limit || cost>best.cost) return;
        uint64_t logical=(v>=0?model.columns[v].logical:0)^(w>=0?model.columns[w].logical:0);
        if (cost==best.cost) {
            if (best.logical!=logical) best.ambiguous=true;
            return;
        }
        best.cost=cost;best.logical=logical;best.ambiguous=false;
        int n=0;
        if (v>=0) best.edits[n++]=v;
        if (w>=0) best.edits[n++]=w;
        for (int j=0;j<Space;j++) for (uint32_t mask=lines[j];mask;mask&=mask-1) {
            int t=__builtin_ctz(mask);
            best.edits[n++]=model.vertical[t*Space+j];
        }
    }
    bool nearby(int v) const {
        const Column& c=model.columns[v];
        return c.lo<=hi+1 && c.hi>=lo-1;
    }
    Solution solve(int limit,bool pairs) {
        Solution best;
        if (first<0) {
            consider(best,vertical_cost,-1,-1,limit);
            return best;
        }
        auto it=model.by_hash.find(hash);
        if (it!=model.by_hash.end()) {
            const auto &g=model.groups[it->second];
            if (g.signature==spatial) {
                for (int v:g.columns) if (nearby(v)) {
                    int cost=toggle(v,vertical_cost);
                    consider(best,cost,v,-1,limit);
                    toggle(v,cost);
                }
            }
        }
        if (!pairs || best.cost<2 || limit<2) return best;
        for (int index:model.by_line[first]) {
            const auto &g=model.groups[index];
            auto other=model.by_hash.find(hash^g.hash);
            if (other==model.by_hash.end()) continue;
            const auto &g2=model.groups[other->second];
            bool matches=true;
            for (unsigned j=0;j<spatial.size();j++)
                matches &= (g.signature[j]^g2.signature[j])==spatial[j];
            if (!matches) continue;
            for (int v:g.columns) if (nearby(v)) {
                int one=toggle(v,vertical_cost);
                for (int w:g2.columns) if (nearby(w)) {
                    int both=toggle(w,one);
                    consider(best,both,v,w,limit);
                    toggle(w,both);
                }
                toggle(v,one);
            }
        }
        return best;
    }
};

bool try_split(const Model& model,const std::vector<int>& defects,int limit,bool pairs,Solution& out) {
    // Disconnected time intervals can each have a different nonvertical fault.
    // Recheck their combined physical support on the original full matrix below.
    Solution combined; combined.cost=0;
    int start=0;
    for (int end=1;end<=int(defects.size());end++) {
        if (end<int(defects.size()) && defects[end]/Space<=defects[end-1]/Space+1) continue;
        if (start==0 && end==int(defects.size())) return false;
        auto part=Segment(model,defects,start,end).solve(limit-combined.cost,pairs);
        if (combined.cost+part.cost>limit || part.ambiguous) return false;
        std::copy_n(part.edits.begin(),part.cost,combined.edits.begin()+combined.cost);
        combined.cost+=part.cost; combined.logical^=part.logical; start=end;
    }
    out=combined;return true;
}

int solve_shot(const Model& m,const uint32_t* residual,int limit,bool pairs,int* edits,uint64_t& logical) {
    std::vector<int> defects;
    for (int w=0;w<Words;w++) for (uint32_t mask=residual[w];mask;mask&=mask-1)
        defects.push_back(32*w+__builtin_ctz(mask));
    if (defects.empty()) return 0;
    if (defects.back()>=Checks) return -2;
    if (int(defects.size())>std::min(160,24*limit)) return -1;
    Solution best;
    // Short, separated time clusters usually need only one or two corrections each.
    bool split=try_split(m,defects,limit,pairs,best);
    if (!split) best=Segment(m,defects,0,defects.size()).solve(limit,pairs);
    if (best.cost>limit || best.ambiguous) return -1;
    std::array<uint32_t,Words> replay{};
    logical=0;
    for (int i=0;i<best.cost;i++) {
        const int v=best.edits[i];
        for (int e=m.ptr[v];e<m.ptr[v+1];e++) {
            int r=m.rows[e];replay[r/32]^=uint32_t(1)<<(r%32);
        }
        logical^=m.columns[v].logical;
        edits[i]=v;
    }
    if (!std::equal(replay.begin(),replay.end(),residual) || logical!=best.logical) return -2;
    return best.cost;
}
}
static thread_local std::string init_error;
extern "C" const char* model_error() {return init_error.c_str();}
extern "C" void* model_create(int n,const int* hp,const int* hr,const int* lp,const int* lr) {
    try {return new Model(n,hp,hr,lp,lr);}
    catch (const std::exception& e) {init_error=e.what();return nullptr;}
}
extern "C" void model_free(void* p) {delete static_cast<Model*>(p);}
extern "C" int finish_batch(void* model,const uint32_t* rows,int batch,int limit,int pairs,
                           int* counts,int* edits,uint64_t* logical) {
    if (!model || limit<1 || limit>MaxEdits) return 1;
    for (int b=0;b<batch;b++) {
        counts[b]=solve_shot(*static_cast<Model*>(model),rows+b*Words,limit,pairs,
                             edits+b*limit,logical[b]);
        if (counts[b]<-1) return 2;
    }
    return 0;
}
