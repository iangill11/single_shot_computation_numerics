struct Pair {
    float first, second;
    int key;
    unsigned sign;
};
__device__ __forceinline__ Pair empty_pair() {return {1e30f,1e30f,0x7fffffff,0};}
__device__ __forceinline__ Pair merge(Pair a,Pair b) {
    a.sign^=b.sign;
    if(b.first<a.first) {a.second=fminf(a.first,b.second); a.first=b.first; a.key=b.key;}
    else if(b.first==a.first) {a.second=a.first; a.key=min(a.key,b.key);}
    else a.second=fminf(a.second,b.first);
    return a;
}
__device__ __forceinline__ Pair warp_pair(Pair a) {
    for(int d=16;d;d>>=1) {
        Pair b={__shfl_xor_sync(0xffffffff,a.first,d),__shfl_xor_sync(0xffffffff,a.second,d),
                __shfl_xor_sync(0xffffffff,a.key,d),__shfl_xor_sync(0xffffffff,a.sign,d)};
        a=merge(a,b);
    }
    return a;
}
template<bool strict> __device__ __forceinline__ unsigned row_parity(
        const float* llr,const int* ptr,const int* ind,int r,int lane) {
    unsigned p=0;
    for(int j=ptr[r]+lane;j<ptr[r+1];j+=32)
        p^=strict?(llr[ind[j]]<0.f):(__float_as_uint(llr[ind[j]])>>31);
    for(int d=16;d;d>>=1)p^=__shfl_xor_sync(0xffffffff,p,d);
    return p;
}
extern "C" __global__ void review_bp(
 const int* ptr,const int* ind,const int* order,const float* alpha,
#if MASKED
 const unsigned char* active,
#endif
 const unsigned char* syndrome,const float* prior,float* posterior,float* messages,
 unsigned char* correction,int* iterations,int* converged,int* residual,
 int n,int m,int edges,int shots,int cap) {
    int b=blockIdx.x,t=threadIdx.x,lane=t&31,w=t>>5,warps=blockDim.x>>5;
    if(b>=shots)return;
    float* post=posterior+(long long)b*n;
    unsigned char* corr=correction+(long long)b*n;
#if MASKED
    if(!active[b]) {
        for(int j=t;j<n;j+=blockDim.x){post[j]=0.f;corr[j]=0;}
        if(!t){iterations[b]=0;converged[b]=0;residual[b]=-1;}
        return;
    }
#else
    prior+=(long long)b*n;
#endif
    const unsigned char* syn=syndrome+(long long)b*m;
    float* msg=messages+(long long)b*edges;
    extern __shared__ float shared[];
    float* llr=shared;float* val=shared+n;
    __shared__ Pair partial[32],total;
    __shared__ int bad,skip,num;
    for(int j=t;j<n;j+=blockDim.x)llr[j]=prior[j];
    for(int j=t;j<edges;j+=blockDim.x)msg[j]=0.f;
    if(!t)bad=m;
    __syncthreads();
    int used=cap,conv=0;
    for(int it=0;it<cap;++it) {
        for(int ci=0;ci<m;++ci) {
            int r=order[it*m+ci],start=ptr[r],degree=ptr[r+1]-start;
            if(!degree)continue;
            Pair p=empty_pair();
            for(int k=t;k<degree;k+=blockDim.x){
                float v=__fsub_rn(llr[ind[start+k]],msg[start+k]);
                val[k]=v;
                float av=fabsf(v);
                Pair next=empty_pair();
                if(av<=1e30f){next.first=av;next.key=(k&1)*8192+k;}
                next.sign=__float_as_uint(v)&0x80000000u;
                p=merge(p,next);
            }
            p=warp_pair(p); if(!lane)partial[w]=p;
            __syncthreads();
            if(!w){
                Pair all=lane<warps?partial[lane]:empty_pair();
                all=warp_pair(all); if(!lane)total=all;
            }
            __syncthreads();
            Pair all=total;
            int arg=(all.first>=1e30f || all.key==0x7fffffff)?0:all.key%8192;
            float v1=__fmul_rn(all.first,alpha[it]),v2=__fmul_rn(all.second,alpha[it]);
            unsigned sign=all.sign^((unsigned)syn[r]<<31);
            for(int k=t;k<degree;k+=blockDim.x) {
                float v=val[k]; unsigned sb=sign^(__float_as_uint(v)&0x80000000u);
                float base=__uint_as_float(__float_as_uint(v1)^sb);
                float result=__fadd_rn(v,base),newmsg=base;
                if(k==arg) {newmsg=__uint_as_float(__float_as_uint(v2)^sb);
                    result=__fadd_rn(__fsub_rn(result,base),newmsg);}
                llr[ind[start+k]]=result; msg[start+k]=newmsg;
            }
            __syncthreads();
        }
        if(!w){
            int last=bad;
            bool hit=last<m && row_parity<false>(llr,ptr,ind,last,lane)!=syn[last];
            if(!lane){skip=hit; if(!hit)bad=m;}
        }
        __syncthreads();
        if(!skip){
            for(int r=w;r<m;r+=warps){
                unsigned parity=row_parity<false>(llr,ptr,ind,r,lane);
                if(!lane && parity!=syn[r])atomicMin(&bad,r);
            }
            __syncthreads();
        }
        if(bad==m){used=it+1;conv=1;break;}
    }
    if(!t)num=0;
    __syncthreads();
    if(!conv){
        int subtotal=0;
        for(int r=w;r<m;r+=warps)subtotal+=(row_parity<true>(llr,ptr,ind,r,lane)!=syn[r]);
        if(!lane)atomicAdd(&num,subtotal);
        __syncthreads();
    }
    for(int j=t;j<n;j+=blockDim.x){post[j]=llr[j];corr[j]=(llr[j]<0.f);}
    if(!t){converged[b]=conv;iterations[b]=used;residual[b]=num;}
}
