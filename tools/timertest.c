/* timertest <period_us> <seconds> <precise 0|1>: count timer pulses and period error histogram */
#include <stdio.h>
#include <stdlib.h>
#include <math.h>
#include <time.h>
#include <pthread.h>
#include <sched.h>
#include <sys/neutrino.h>
#include <sys/syspage.h>
int main(int argc,char**argv){
    long per=argc>1?atol(argv[1]):1000; int secs=argc>2?atoi(argv[2]):5; int precise=argc>3?atoi(argv[3]):1;
    struct sched_param sp={.sched_priority=50}; pthread_setschedparam(pthread_self(),SCHED_FIFO,&sp);
    int chid=ChannelCreate(_NTO_CHF_PRIVATE); int coid=ConnectAttach(0,0,chid,_NTO_SIDE_CHANNEL,0);
    struct sigevent ev; SIGEV_PULSE_INIT(&ev,coid,50,1,0); timer_t t; timer_create(CLOCK_MONOTONIC,&ev,&t);
    struct itimerspec its={{0,per*1000},{0,per*1000}}; timer_settime(t,precise?TIMER_PRECISE:0,&its,NULL);
    double cps=SYSPAGE_ENTRY(qtime)->cycles_per_sec; unsigned long long prev=0; long n=0; double mx=0,sum=0; long h[8]={0};
    struct timespec a,b; clock_gettime(CLOCK_MONOTONIC,&a);
    long target=secs*1000000L/per;
    while(n<target){ struct _pulse p; MsgReceivePulse(chid,&p,sizeof p,NULL); unsigned long long c=ClockCycles();
      if(prev){ double e=fabs((c-prev)*1e6/cps-per); sum+=e; if(e>mx)mx=e; int k=e<10?0:e<50?1:e<100?2:e<250?3:e<500?4:e<1000?5:e<2000?6:7; h[k]++; } prev=c; n++; }
    clock_gettime(CLOCK_MONOTONIC,&b); double el=(b.tv_sec-a.tv_sec)+(b.tv_nsec-a.tv_nsec)/1e9;
    printf("period %ld us precise=%d: %ld pulses in %.2f s (%.0f Hz), err mean %.1f us max %.1f us\n",per,precise,n,el,n/el,sum/(n-1),mx);
    printf("hist <10:%ld <50:%ld <100:%ld <250:%ld <500:%ld <1000:%ld <2000:%ld >=2000:%ld\n",h[0],h[1],h[2],h[3],h[4],h[5],h[6],h[7]);
    return 0; }
