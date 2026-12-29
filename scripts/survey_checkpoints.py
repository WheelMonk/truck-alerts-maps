import sys,json,csv,math
roads,cands=sys.argv[1:3]; state=sys.argv[3]
rows=[r for r in csv.DictReader(open('scripts/border-checkpoints.csv')) if r['state']==state]
def feats(p):
    for l in open(p):
        l=l.strip('\x1e\n ')
        if l: yield json.loads(l)
def pts(g):
    c=g['coordinates']
    while c and isinstance(c[0][0] if isinstance(c[0],list) else 0,list): c=c[0]
    return [c] if not isinstance(c[0],list) else c
def d(a,b,x,y): return math.hypot((x-b)*111320*math.cos(math.radians(a)),(y-a)*110574)
print('== candidates')
C=[]
for f in feats(cands):
    p=pts(f['geometry']); x=sum(q[0] for q in p)/len(p); y=sum(q[1] for q in p)/len(p)
    pr=f['properties']; near=min(((d(float(r['lat']),float(r['lon']),x,y),r['id']) for r in rows),default=None)
    print(round(y,5),round(x,5),near and (round(near[0]),near[1]),{k:v for k,v in pr.items() if not k.startswith('addr') and k not in('source',)})
print('== roads')
best={r['id']:[] for r in rows}
for f in feats(roads):
    p=pts(f['geometry']); pr=f['properties']
    for r in rows:
        la,lo=float(r['lat']),float(r['lon'])
        if abs(p[0][1]-la)>.6 or abs(p[0][0]-lo)>.6: continue
        m=1e9
        for a,b in zip(p,p[1:]):
            k=math.cos(math.radians(la)); ax,ay=(a[0]-lo)*111320*k,(a[1]-la)*110574; bx,by=(b[0]-lo)*111320*k,(b[1]-la)*110574
            L=(bx-ax)**2+(by-ay)**2; t=0 if L==0 else max(0,min(1,-(ax*(bx-ax)+ay*(by-ay))/L)); m0=math.hypot(ax+t*(bx-ax),ay+t*(by-ay))
            if m0<m: m=m0; brg=(math.degrees(math.atan2(bx-ax,by-ay))+360)%360
        if m<1500: best[r['id']].append((round(m),pr.get('ref'),pr.get('name'),pr.get('highway'),pr.get('oneway'),round(brg)))
for k,v in best.items(): print(k,sorted(v,key=lambda t:t[0])[:7])
