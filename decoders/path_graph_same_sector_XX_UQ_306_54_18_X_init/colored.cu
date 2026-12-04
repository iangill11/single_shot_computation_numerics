#include <cuda_fp16.h>
#define SHOTS 32
#define GROUPS 16

// phi is its own inverse. Beyond five, 2 exp(-x) is its leading term.
__device__ __forceinline__ float phi(float x) {
    float t=__expf(-fmaxf(x,1.e-6f));
    return x>5.f ? 2.f*t : __logf((1.f+t)/(1.f-t));
}

template<bool sp> __device__ __forceinline__ void sweep(
    const int* ptr,const int* col,const int* order,const unsigned char* syndrome,
    const int offset,const int n,const int edges,const int cap,const float alpha,
    __half* message,float* posterior) {
    const int lane=threadIdx.x, w=threadIdx.y, tile=blockIdx.y;
    const int r=order[offset+blockIdx.x], begin=ptr[r], end=ptr[r+1];
    const int b=tile*SHOTS+lane;
    message+=(long long)tile*edges*SHOTS+lane;
    posterior+=(long long)tile*n*SHOTS+lane;
    float sum=0.f, m1=1.e10f, m2=1.e10f;
    int neg=0;
    for(int e=begin+w;e<end;e+=GROUPS) {
        float v=posterior[col[e]*SHOTS]-__half2float(message[e*SHOTS]);
        float a=fabsf(v);
        neg^=v<0;
        if(sp)sum+=phi(a);
        else if(a<m1){m2=m1;m1=a;}else{m2=fminf(m2,a);}
    }
    __shared__ float first[GROUPS][SHOTS], second[GROUPS][SHOTS];
    __shared__ int sign[GROUPS][SHOTS];
    first[w][lane]=sp?sum:m1;
    if(!sp)second[w][lane]=m2;
    sign[w][lane]=neg;
    __syncthreads();
    if(w==0){
        int odd=syndrome[(long long)r*cap+b];
        float a=sp?0.f:1.e10f,c=1.e10f;
        #pragma unroll
        for(int i=0;i<GROUPS;i++){
            float f=first[i][lane];odd^=sign[i][lane];
            if(sp)a+=f;
            else if(f<a){c=fminf(a,second[i][lane]);a=f;}
            else c=fminf(c,f);
        }
        first[0][lane]=a;
        if(!sp)second[0][lane]=c;
        sign[0][lane]=odd;
    }
    __syncthreads();
    float a=first[0][lane],z=sp?0.f:second[0][lane];
    int odd=sign[0][lane];
    for(int e=begin+w;e<end;e+=GROUPS){
        int vslot=col[e]*SHOTS, eslot=e*SHOTS;
        float v=posterior[vslot]-__half2float(message[eslot]);
        float strength=sp?phi(a-phi(fabsf(v))):(fabsf(v)==a?z:a);
        // Long min-sum runs can overflow FP16 in locally satisfied regions.
        // A finite edge LLR also bounds the in-place FP32 posterior.
        #if LIMIT_MESSAGES
        strength=fminf(20.f,strength);
        #endif
        __half updated=__float2half_rn(((v<0)^odd ? -alpha:alpha)*strength);
        message[eslot]=updated;
        posterior[vslot]=v+__half2float(updated);
    }
}

#define ARGS const int* ptr,const int* col,const int* order,const unsigned char* syndrome,int offset,int n,int edges,int cap,float alpha,__half* message,float* posterior
#define PASS ptr,col,order,syndrome,offset,n,edges,cap,alpha,message,posterior
extern "C" __global__ void sum_product(ARGS){sweep<true>(PASS);}
extern "C" __global__ void min_sum(ARGS){sweep<false>(PASS);}

extern "C" __global__ void reset(const float* weight,float* posterior,int n,int total){
    int i=blockIdx.x*blockDim.x+threadIdx.x;
    if(i<total)posterior[i]=weight[(i/SHOTS)%n];
}
extern "C" __global__ void decision(const float* posterior,unsigned char* word,int n,int cap){
    int i=blockIdx.x*blockDim.x+threadIdx.x;
    if(i<n*cap){
        int v=i/cap,b=i%cap;
        word[i]=posterior[((long long)(b/SHOTS)*n+v)*SHOTS+(b%SHOTS)]<0.f;
    }
}
