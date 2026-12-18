"""WHITE / СВОИ. A deterministic 15-second motion design film.

Run with the bundled Python runtime. No network or external assets are needed.
The official supplied mark is composited into an original animated design.
"""
from __future__ import annotations

import argparse
import functools
import math
from pathlib import Path
import shutil
import subprocess
import sys
import time
import wave

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageFilter

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "tools"))
import imageio_ffmpeg

W, H = 1920, 1080
FPS = 60
DURATION = 15
BG = (10, 14, 29)
CYAN = (139, 224, 249)
ICE = (232, 248, 252)
MUTED = (104, 125, 145)
FONT = Path("C:/Windows/Fonts")
BOUNDARIES = [0, 5/2.4, 11/2.4, 17/2.4, 24/2.4, 29/2.4, 15]
SCENE_NAMES = ["АНОНИМНОСТЬ", "ТВОЙ ГОЛОС", "СВОБОДА ОБЩЕНИЯ", "КРУГ СВОИХ", "БЫТЬ СОБОЙ", "WHITE"]
RESAMPLE = Image.Resampling.BICUBIC


def clamp(x, a=0.0, b=1.0):
    return min(b, max(a, x))


def ease(x):
    x = clamp(x)
    return 1-(1-x)**4


def smooth(x):
    x = clamp(x)
    return x*x*(3-2*x)


def lerp(a, b, u):
    return a+(b-a)*u


@functools.lru_cache(maxsize=128)
def font(size, style="bold"):
    f = {"bold": "arialbd.ttf", "black": "seguibl.ttf", "regular": "arial.ttf", "mono": "consola.ttf"}[style]
    return ImageFont.truetype(str(FONT/f), int(size))


@functools.lru_cache(maxsize=400)
def text_asset(s, size, color=ICE, style="bold", outline=False, tracking=0):
    f = font(size, style)
    b = f.getbbox(s)
    pad = 5
    width = int(f.getlength(s)+max(0,len(s)-1)*tracking+pad*2)
    height = b[3]-b[1]+pad*2
    im = Image.new("RGBA", (max(1,width), max(1,height)))
    d = ImageDraw.Draw(im)
    if tracking:
        x = pad
        for c in s:
            d.text((x,pad-b[1]), c, font=f, fill=color if not outline else (0,0,0,0), stroke_width=2 if outline else 0, stroke_fill=color)
            x += f.getlength(c)+tracking
    else:
        d.text((pad,pad-b[1]), s, font=f, fill=color if not outline else (0,0,0,0), stroke_width=2 if outline else 0, stroke_fill=color)
    return im


def composite(im, asset, x, y, opacity=1, scale=1, angle=0, anchor="lt"):
    if opacity <= 0 or scale <= 0:
        return
    if abs(scale-1)>.001:
        asset = asset.resize((max(1,round(asset.width*scale)), max(1,round(asset.height*scale))), RESAMPLE)
    if angle:
        asset = asset.rotate(angle, RESAMPLE, expand=True)
    if opacity < .999:
        asset=asset.copy()
        asset.putalpha(asset.getchannel("A").point(lambda v: int(v*clamp(opacity))))
    if anchor == "center":
        x-=asset.width/2
        y-=asset.height/2
    elif anchor == "right":
        x-=asset.width
    im.alpha_composite(asset, (round(x),round(y)))


def txt(im, s, size, x, y, color=ICE, style="bold", opacity=1, scale=1, angle=0, anchor="lt", outline=False, tracking=0):
    composite(im, text_asset(s,size,color,style,outline,tracking), x,y,opacity,scale,angle,anchor)


def enter_txt(im, s, size, x, y, local, delay=0, color=ICE, outline=False, tracking=0):
    u=ease((local-delay)/.50)
    txt(im,s,size,x+100*(1-u),y+75*(1-u),color,opacity=u,scale=.90+.10*u,outline=outline,tracking=tracking)


@functools.lru_cache(maxsize=1)
def logo_base():
    src=Image.open(ROOT/"assets"/"WHITE-android-dark-1024.png").convert("RGB")
    arr=np.array(src)
    alpha=np.clip((arr[:,:,2].astype(float)-arr[:,:,0].astype(float)-10)/90,0,1)
    # Preserve the exact supplied silhouette and its original light-blue color.
    mask=(arr[:,:,0]>65)&(arr[:,:,1]>150)&(arr[:,:,2]>180)
    ys,xs=np.where(mask)
    bounds=(xs.min()-8,ys.min()-8,xs.max()+9,ys.max()+9)
    rgba=Image.new("RGBA",src.size,CYAN+(0,))
    rgba.putalpha(Image.fromarray((mask.astype(np.uint8)*255)))
    return rgba.crop(bounds)


@functools.lru_cache(maxsize=32)
def logo(size):
    a=logo_base()
    return a.resize((size,round(size*a.height/a.width)),Image.Resampling.LANCZOS)


@functools.lru_cache(maxsize=16)
def glow(size, rgb=CYAN, strength=100):
    y,x=np.mgrid[-1:1:complex(size),-1:1:complex(size)]
    a=np.maximum(0,1-np.sqrt(x*x+y*y))**2*strength
    out=np.zeros((size,size,4),np.uint8)
    out[:,:,:3]=rgb
    out[:,:,3]=a.astype(np.uint8)
    return Image.fromarray(out)


@functools.lru_cache(maxsize=1)
def background():
    y,x=np.mgrid[0:H,0:W]
    base=np.zeros((H,W,4),np.uint8)
    radial=np.exp(-(((x-W*.70)/(W*.55))**2+((y-H*.56)/(H*.67))**2)*2.3)
    rng=np.random.default_rng(48)
    grain=rng.uniform(-1.3,1.3,(H,W))
    for c in range(3):
        base[:,:,c]=np.clip(BG[c]+radial*[1,8,12][c]+grain,0,255)
    base[:,:,3]=255
    return Image.fromarray(base)


def grid(im,t,bright=False):
    d=ImageDraw.Draw(im)
    c=(44,71,87,255) if bright else (24,38,53,255)
    # A slowly drifting architectural grid, with broken rather than solid borders.
    xoff=(t*16)%120
    for x in np.arange(-120,W+120,120):
        d.line((int(x+xoff),130,int(x+xoff),H-106),fill=c,width=1)
    for y in range(130,H-100,120):
        d.line((70,y,W-70,y),fill=c,width=1)
    for x,y in [(73,134),(W-74,134),(73,H-134),(W-74,H-134)]:
        d.line((x-6,y,x+6,y),fill=CYAN,width=1)
        d.line((x,y-6,x,y+6),fill=CYAN,width=1)


def frame_chrome(im,t,scene,light=False):
    c=BG if light else CYAN
    secondary=(28,65,75) if light else MUTED
    if light:
        txt(im,"WHITE",26,82,49,c,tracking=3)
    else:
        composite(im,logo(34),83,50)
        txt(im,"WHITE",24,132,54,ICE,tracking=3)
    txt(im,"СВОБОДА БЫТЬ СОБОЙ",16,295,58,secondary,style="mono",tracking=1)
    txt(im,"MOTION / 001",16,W-82,58,secondary,style="mono",anchor="right",tracking=2)
    txt(im,f"0{scene+1} / {SCENE_NAMES[scene]}",17,82,H-77,secondary,style="mono",tracking=2)
    txt(im,f"{int(t):02d}:{int((t%1)*FPS):02d}  /  00:15",17,W-82,H-77,secondary,style="mono",anchor="right",tracking=1)
    d=ImageDraw.Draw(im)
    d.line((82,H-102,W-82,H-102),fill=secondary,width=1)
    d.line((82,H-102,82+(W-164)*t/15,H-102),fill=c,width=3)


def orbit(im,t,center=(1390,535),radius=335,alpha=1,mode=0):
    # Project a toroidal ribbon into perspective. Depth sorting gives real overlap.
    cx,cy=center
    items=[]
    rot=t*.55
    ay=.45+.18*math.sin(t*.5)
    for i in range(160):
        a=i/160*math.tau
        for edge in (0,1):
            rad=radius+(edge-.5)*36
            x=rad*math.cos(a)
            y=rad*math.sin(a)*math.cos(ay)
            z=rad*math.sin(a)*math.sin(ay)
            xr=x*math.cos(rot)-y*math.sin(rot)
            yr=x*math.sin(rot)+y*math.cos(rot)
            perspective=1/(1-z/1400)
            if edge==0:
                p1=(cx+xr*perspective,cy+yr*perspective)
                depth=z
            else:
                p2=(cx+xr*perspective,cy+yr*perspective)
        light=.30+.70*max(0,math.cos(a-1.0))**2
        color=tuple(int(v*light*alpha) for v in CYAN)+(255,)
        items.append((depth,p1,p2,color))
    d=ImageDraw.Draw(im)
    for z,p1,p2,c in sorted(items,key=lambda a:a[0]):
        d.line([p1,p2],fill=c,width=4)
    d.ellipse((cx-radius-26,cy-radius-26,cx+radius+26,cy+radius+26),outline=(31,69,83,255),width=1)
    for i in range(60):
        a=i/60*math.tau+t*.06
        r=radius+43
        x,y=cx+r*math.cos(a),cy+r*math.sin(a)
        rr=r+(10 if i%5==0 else 4)
        d.line((x,y,cx+rr*math.cos(a),cy+rr*math.sin(a)),fill=(70,109,126,255),width=2)


@functools.lru_cache(maxsize=1)
def anon_card():
    im=Image.new("RGBA",(590,630))
    d=ImageDraw.Draw(im)
    d.rounded_rectangle((10,10,579,619),radius=34,fill=(17,30,45,255),outline=(86,149,166,255),width=2)
    d.line((48,99,541,99),fill=(42,74,90,255),width=1)
    txt(im,"WHITE / ID",21,48,43,CYAN,style="mono",tracking=2)
    txt(im,"●",19,520,43,CYAN)
    # Abstract anonymous avatar: no biometric promises or invented product specs.
    d.ellipse((173,151,417,395),outline=(56,102,120,255),width=1)
    d.ellipse((191,169,399,377),outline=(29,66,84,255),width=14)
    d.ellipse((262,215,326,279),fill=CYAN)
    d.arc((220,279,371,391),185,355,fill=CYAN,width=18)
    txt(im,"@incognito",42,295,429,ICE,anchor="center")
    txt(im,"ИМЯ НЕ ОПРЕДЕЛЯЕТ ТЕБЯ",16,295,489,MUTED,style="mono",anchor="center",tracking=1)
    for i in range(45):
        x=51+i*7
        d.rectangle((x,546,x+(2 if i%3 else 4),581 if i%2 else 566),fill=(89,138,151,255))
    composite(im,logo(39),496,546)
    return im


@functools.lru_cache(maxsize=1)
def member_card():
    im=Image.new("RGBA",(880,548))
    d=ImageDraw.Draw(im)
    d.rounded_rectangle((7,7,872,540),radius=35,fill=(14,25,39,255),outline=CYAN,width=3)
    # Engraved wireframe pattern.
    for i in range(13):
        d.arc((425-i*26,75-i*12,947+i*9,622+i*12),170,327,fill=(25,56,71,255),width=2)
    d.rounded_rectangle((28,27,851,520),radius=24,outline=(35,70,87,255),width=1)
    txt(im,"WHITE",63,63,55,ICE,tracking=5)
    txt(im,"КЛУБ СВОИХ",19,66,133,CYAN,style="mono",tracking=3)
    txt(im,"СВОЙ",106,62,269,ICE,tracking=3)
    txt(im,"ЧЕЛОВЕК",60,67,380,CYAN,tracking=2)
    txt(im,"УЧАСТНИК / 001",16,66,482,MUTED,style="mono",tracking=2)
    composite(im,logo(195),653,182)
    d.line((627,70,627,476),fill=(38,77,92,255),width=1)
    d.rounded_rectangle((666,415,815,458),radius=20,outline=CYAN,width=1)
    txt(im,"В КРУГУ",15,742,437,CYAN,style="mono",anchor="center",tracking=2)
    # Chip engraving.
    d.rounded_rectangle((543,60,587,100),radius=6,outline=(134,176,184,255),width=2)
    d.line((552,60,552,100),fill=(92,130,141,255),width=1)
    d.line((575,60,575,100),fill=(92,130,141,255),width=1)
    return im


def perspective_card(asset,t,cx,cy,width,yaw=0,pitch=0,tilt=0):
    # Homography: map a flat card to a freely moving 3D quadrilateral.
    aw,ah=asset.size
    corners=[]
    for x,y in [(-aw/2,-ah/2),(aw/2,-ah/2),(aw/2,ah/2),(-aw/2,ah/2)]:
        xx=x*math.cos(yaw)
        zz=-x*math.sin(yaw)
        yy=y*math.cos(pitch)-zz*math.sin(pitch)
        zz=y*math.sin(pitch)+zz*math.cos(pitch)
        xx,yy=xx*math.cos(tilt)-yy*math.sin(tilt),xx*math.sin(tilt)+yy*math.cos(tilt)
        p=1/(1-zz/1600)
        corners.append((cx+xx*p*width/aw,cy+yy*p*width/aw))
    left=math.floor(min(p[0] for p in corners))-5
    top=math.floor(min(p[1] for p in corners))-5
    right=math.ceil(max(p[0] for p in corners))+5
    bottom=math.ceil(max(p[1] for p in corners))+5
    src=[(0,0),(aw,0),(aw,ah),(0,ah)]
    matrix=[]
    vec=[]
    for (xd,yd),(xs,ys) in zip(corners,src):
        xd-=left;yd-=top
        matrix.append([xd,yd,1,0,0,0,-xs*xd,-xs*yd]);vec.append(xs)
        matrix.append([0,0,0,xd,yd,1,-ys*xd,-ys*yd]);vec.append(ys)
    coeff=np.linalg.solve(np.array(matrix),np.array(vec))
    projected=asset.transform((right-left,bottom-top),Image.Transform.PERSPECTIVE,coeff,RESAMPLE)
    return projected,left,top


@functools.lru_cache(maxsize=16)
def bubble(s,who,width,cyan=False):
    im=Image.new("RGBA",(width,145))
    d=ImageDraw.Draw(im)
    col=CYAN if cyan else (23,41,57,255)
    textcol=BG if cyan else ICE
    d.rounded_rectangle((1,1,width-2,139),radius=25,fill=col,outline=None if cyan else (60,113,132,255),width=1)
    txt(im,who,16,25,19,(42,82,96) if cyan else MUTED,style="mono",tracking=2)
    txt(im,s,32,25,62,textcol)
    d.ellipse((width-38,25,width-31,32),fill=(28,74,87) if cyan else CYAN)
    return im


def anonymous(im,t,u):
    local=t-BOUNDARIES[0]
    composite(im,glow(1000,strength=55),1445,540,anchor="center")
    orbit(im,t+.4,(1440,543),305,alpha=.82)
    # Anonymous face floats inside a restrained moving ring.
    a=Image.new("RGBA",(360,360))
    d=ImageDraw.Draw(a)
    d.ellipse((20,20,340,340),outline=(48,94,113,255),width=1)
    d.ellipse((136,99,224,187),fill=CYAN)
    d.arc((78,179,282,331),185,355,fill=CYAN,width=24)
    composite(im,a,1440,540,anchor="center",scale=1.05,angle=math.sin(t*2)*3,opacity=ease(local/.45))
    txt(im,"?",120,1440,750,CYAN,anchor="center",opacity=.6)
    enter_txt(im,"ИМЯ?",238,111,283,local-.08,color=ICE)
    enter_txt(im,"НЕВАЖНО.",170,111,505,local,.38,color=CYAN)
    enter_txt(im,"ВАЖНО — КТО ТЫ ЕСТЬ.",29,120,730,local,.90,color=ICE,tracking=2)
    txt(im,"01 / NO LABELS",16,1440,185,MUTED,style="mono",anchor="center",tracking=3)
    # Fine overshooting motion accent, timed with the second kick.
    e=ease((local-.4)/.55)
    ImageDraw.Draw(im).line((121,685,121+740*e,685),fill=CYAN,width=5)


def voice(im,t,u):
    local=t-BOUNDARIES[1]
    txt(im,"АНОНИМНОСТЬ",180,90-local*45,150,(24,48,65),outline=True,tracking=6)
    composite(im,glow(900,strength=55),438,546,anchor="center")
    card=anon_card()
    arrival=ease(local/.65)
    p,x,y=perspective_card(card,t,450+160*(1-arrival),555,430+85*arrival,yaw=.95*(1-arrival)+.18*math.sin(local*1.8),pitch=.08,tilt=-.08+.035*math.sin(t*2))
    composite(im,p,x,y,opacity=ease(local/.45))
    enter_txt(im,"ТВОЙ",166,866,330,local,.12)
    enter_txt(im,"ГОЛОС.",166,866,501,local,.26,color=CYAN)
    enter_txt(im,"БЕЗ ЯРЛЫКОВ.",33,878,719,local,.58,color=ICE,tracking=2)
    d=ImageDraw.Draw(im)
    for i in range(31):
        x=882+i*24
        h=8+42*abs(math.sin(i*.42-t*5))*ease(local/.7)
        d.rounded_rectangle((x,829-h,x+5,829+h),radius=2,fill=CYAN if i%3==0 else (49,92,110,255))


def speak(im,t,u):
    local=t-BOUNDARIES[2]
    composite(im,glow(1100,strength=38),1480,510,anchor="center")
    # Messages emerge as distinct objects and gently drift in depth.
    orbit(im,t+2,(1430,540),344,alpha=.45)
    enter_txt(im,"ГОВОРИ",150,112,331,local,.05)
    enter_txt(im,"СВОБОДНО.",142,112,502,local,.23,color=CYAN)
    enter_txt(im,"В ТВОЁМ РИТМЕ. ТВОИМ ГОЛОСОМ.",23,121,720,local,.56,tracking=1)
    messages=[("Можно быть собой?","@incognito",520,1120,320,False,.18,-4),
              ("Ты среди своих.","@свой",474,1270,521,True,.54,3),
              ("Тогда я остаюсь.","@incognito",485,1130,726,False,.92,-2)]
    for s,who,width,x,y,c,delay,ang in messages:
        e=ease((local-delay)/.45)
        dy=math.sin(local*1.9+delay*3)*8
        composite(im,bubble(s,who,width,c),x+230*(1-e),y+dy,opacity=e,scale=.86+.14*e,angle=ang)


def club(im,t,u):
    local=t-BOUNDARIES[3]
    composite(im,glow(1200,strength=70),1330,520,anchor="center")
    orbit(im,t*.65,(1355,532),362,alpha=.65)
    txt(im,"КРУГ СВОИХ",153,96-local*25,165,(22,48,62),outline=True,tracking=7)
    enter_txt(im,"СВОИ",174,111,367,local,.08)
    enter_txt(im,"ПОЙМУТ.",151,111,548,local,.25,color=CYAN)
    enter_txt(im,"НА ОДНОЙ ВОЛНЕ.",27,120,761,local,.60,tracking=2)
    a=member_card().copy()
    # Specular illumination sweeps over the card without changing the mark.
    yy,xx=np.mgrid[0:a.height,0:a.width]
    loc=lerp(-420,1600,clamp(local/2.9))
    shine=np.exp(-((xx+yy*.55-loc)/100)**2)*38
    shineim=Image.new("RGBA",a.size,(206,245,255,0))
    shineim.putalpha(Image.fromarray(shine.astype(np.uint8)))
    mask=Image.new("L",a.size)
    ImageDraw.Draw(mask).rounded_rectangle((8,8,871,539),radius=34,fill=255)
    shineim.putalpha(Image.fromarray(np.minimum(np.array(mask),shine.astype(np.uint8))))
    a.alpha_composite(shineim)
    e=ease(local/.68)
    p,x,y=perspective_card(a,t,1373+220*(1-e),553,790*(.70+.30*e),yaw=-1.05*(1-e)+.04+.14*math.sin(local*1.6),pitch=-.10+.08*math.sin(local),tilt=.21-.23*e+.02*math.sin(local*2))
    composite(im,p,x,y,opacity=e)
    txt(im,"ВХОД В ТВОЙ КРУГ",16,1390,910,MUTED,style="mono",anchor="center",tracking=3,opacity=ease((local-.65)/.5))


def yourself(im,t,u):
    local=t-BOUNDARIES[4]
    d=ImageDraw.Draw(im)
    # Graphic full-bleed light interlude gives the reel its largest contrast cut.
    im.paste(CYAN,(0,0,W,H))
    for i in range(-1,7):
        txt(im,"СВОБОДА",134,-300+(i%2)*240-local*80,120+i*136,(112,200,230),outline=True,tracking=8)
    e=ease(local/.4)
    txt(im,"БЫТЬ",258,119,282+100*(1-e),BG,opacity=e)
    e2=ease((local-.15)/.42)
    txt(im,"СОБОЙ.",258,119,534+100*(1-e2),BG,opacity=e2)
    txt(im,"ЭТО ТВОЯ ТЕРРИТОРИЯ.",29,130,839,BG,tracking=3,opacity=ease((local-.5)/.5))
    # Branded stamp with rings, keeping the official logo silhouette.
    x,y=1470,547
    d=ImageDraw.Draw(im)
    rr=205+9*math.sin(local*4)
    d.ellipse((x-rr,y-rr,x+rr,y+rr),fill=BG)
    d.ellipse((x-rr-27,y-rr-27,x+rr+27,y+rr+27),outline=(53,121,145),width=2)
    composite(im,logo(225),x,y,anchor="center",angle=-6+12*e)
    txt(im,"WHITE / СВОИ",17,1470,842,BG,style="mono",anchor="center",tracking=3)


def finale(im,t,u):
    local=t-BOUNDARIES[5]
    composite(im,glow(1180,strength=57),950,480,anchor="center")
    # A subtle portal settles behind the final lock-up.
    d=ImageDraw.Draw(im)
    for r in [330,375,450,560]:
        pulse=1+0.015*math.sin(t*1.9+r)
        rx=r*1.6*pulse
        ry=r*.65*pulse
        d.ellipse((960-rx,510-ry,960+rx,510+ry),outline=(23,48,65,255),width=1)
    e=ease(local/.72)
    composite(im,logo(203),960,314+100*(1-e),anchor="center",opacity=e,scale=.5+.5*e)
    txt(im,"WHITE",219,960,548+65*(1-e),ICE,anchor="center",tracking=14,opacity=e,scale=.9+.1*e)
    tag=ease((local-.60)/.65)
    txt(im,"ТВОЙ КРУГ. ТВОЙ ГОЛОС.",35,960,716+25*(1-tag),CYAN,anchor="center",tracking=3,opacity=tag)
    txt(im,"МЕССЕНДЖЕР ДЛЯ СВОИХ",17,960,799,MUTED,style="mono",anchor="center",tracking=4,opacity=ease((local-.85)/.6))
    for x in [435,1485]:
        d.line((x,280,x,805),fill=(42,79,94,255),width=1)
        d.line((x-8,280,x+8,280),fill=CYAN,width=2)
        d.line((x-8,805,x+8,805),fill=CYAN,width=2)


SCENES=[anonymous,voice,speak,club,yourself,finale]


def render(t,transitions=True):
    scene=next((i for i in range(6) if BOUNDARIES[i]<=t<BOUNDARIES[i+1]),5)
    local=t-BOUNDARIES[scene]
    im=background().copy()
    grid(im,t)
    SCENES[scene](im,t,local/(BOUNDARIES[scene+1]-BOUNDARIES[scene]))
    # Dolly into the design while UI framing stays stationary. Every shot has
    # a distinct camera direction and a clean settle for reading the Russian.
    if scene!=5:
        duration=BOUNDARIES[scene+1]-BOUNDARIES[scene]
        z=1+.034*smooth(local/duration)
        if scene==4:z=1.026-.020*smooth(local/duration)
        focusx=[830,840,890,980,900][scene]
        focusy=540
        im=im.transform((W,H),Image.Transform.AFFINE,(1/z,0,focusx*(1-1/z),0,1/z,focusy*(1-1/z)),RESAMPLE)
    frame_chrome(im,t,scene,scene==4)
    if scene==0 and local<.45:
        p=clamp(local/.45)
        composite(im,logo(700),960+1200*p,530,anchor="center",scale=1.3-p*.8,opacity=(1-ease(p))*.85,angle=-20+40*p)
    # Fast graphic shutter bridges scenes. No large strobe flashes.
    if transitions and scene>0 and local<.16:
        p=local/.16
        d=ImageDraw.Draw(im)
        # Sweeping oblique panels, staggered across the image.
        for k in range(3):
            x=lerp(-2200,2300,p)+k*175
            d.polygon([(x-340,-2),(x+50,-2),(x+520,H+2),(x+130,H+2)],fill=BG if scene==4 else CYAN)
    # Subtle kick response appears only on motion accents, not full-screen flashing.
    beat=(t*2.4)%1
    if beat<.12 and scene not in (4,5):
        d=ImageDraw.Draw(im)
        d.line((82,130,130+80*(1-beat/.12),130),fill=CYAN,width=2)
    return im.convert("RGB")


def make_audio():
    sr=48000
    n=sr*DURATION
    left=np.zeros(n,np.float64)
    right=np.zeros(n,np.float64)
    rng=np.random.default_rng(132)

    def add(signal,start,gain=1,pan=0):
        i=int(start*sr)
        if i>=n:return
        if i<0: signal=signal[-i:];i=0
        signal=signal[:n-i]
        left[i:i+len(signal)]+=signal*gain*math.sqrt((1-pan)/2)
        right[i:i+len(signal)]+=signal*gain*math.sqrt((1+pan)/2)

    # 144 BPM original electronic groove: punchy kick, warm bass, metallic hats.
    beat=1/2.4
    for k in range(36):
        start=k*beat
        x=np.arange(int(sr*.30))/sr
        freq=47+118*np.exp(-x*40)
        ph=2*np.pi*np.cumsum(freq)/sr
        kick=np.sin(ph)*np.exp(-x*15)*(1-np.exp(-x*600))
        kick+=rng.normal(0,1,len(x))*.10*np.exp(-x*190)
        if k<35:add(kick,start,.91 if k%4==0 else .73)
        # Syncopated bass after the transient, D-minor movement.
        if k>=4 and k<32:
            notes=[73.416,73.416,87.307,65.406,73.416,110,87.307,65.406]
            f=notes[(k//2)%8]
            x=np.arange(int(sr*.255))/sr
            bass=(np.sin(2*np.pi*f*x)+.25*np.sin(4*np.pi*f*x)+.10*np.sin(6*np.pi*f*x))
            env=(1-np.exp(-x*180))*np.exp(-x*13)
            add(np.tanh(bass*1.6)*env,start+.10,.31)
        for off in [0,.5]:
            if k<3 and off==0:continue
            x=np.arange(int(sr*.075))/sr
            noise=rng.normal(0,1,len(x))
            high=noise-np.concatenate([[0],noise[:-1]])
            hat=high*np.exp(-x*(75 if off==0 else 43))
            add(hat,start+off*beat,.043 if off==0 else .07,pan=(-.34 if k%2 else .34))
        if k%4 in [1,3] and k<33:
            x=np.arange(int(sr*.18))/sr
            sn=rng.normal(0,1,len(x))
            sn=(sn-np.concatenate([[0],sn[:-1]]))*.5
            env=np.exp(-x*23)*(1-np.exp(-x*600))
            sn=(sn+.25*np.sin(2*np.pi*186*x))*env
            add(sn,start,.15)

    # Airy D minor arpeggio, with stereo delays.
    pitches=[293.665,440,523.251,349.228,293.665,523.251,440,587.33]
    for k in range(8,33):
        x=np.arange(int(sr*.64))/sr
        f=pitches[k%len(pitches)]
        wavelet=(np.sin(2*np.pi*f*x)+.26*np.sin(2*np.pi*f*2.003*x)+.12*np.sin(2*np.pi*f*4*x))
        envelope=(1-np.exp(-x*130))*np.exp(-x*9)
        synth=wavelet*envelope
        add(synth,k*beat+.207,.105,pan=math.sin(k)*.45)
        add(synth,k*beat+.207+beat*.75,.047,pan=-math.sin(k)*.7)

    # Designed swishes lead each title cut; stereo movement reinforces camera motion.
    for cut in BOUNDARIES[1:-1]:
        length=.44
        x=np.arange(int(sr*length))/sr
        noise=rng.normal(0,1,len(x))
        noise=(noise+np.roll(noise,1)+np.roll(noise,2))/3
        env=np.sin(np.pi*x/length)**3
        chirp=np.sin(2*np.pi*(350*x+3200*x*x))*.2
        add((noise*.50+chirp)*env,cut-.25,.20,pan=-.45)
        add((noise*.4-chirp)*env,cut-.20,.16,pan=.45)
        x=np.arange(int(sr*.65))/sr
        impact=np.sin(2*np.pi*(51*x+2*(1-np.exp(-x*12))))*np.exp(-x*12)
        add(impact,cut,.23)

    # Brand resolve at the final lock-up.
    for j,f in enumerate([293.665,440,587.33]):
        x=np.arange(int(sr*2.5))/sr
        note=np.sin(2*np.pi*f*x)*np.exp(-x*1.8)*(1-np.exp(-x*35))
        add(note,BOUNDARIES[5]+.2+j*.12,.11,pan=(j-1)*.35)
    tt=np.arange(n)/sr
    fade=np.minimum(1,tt/.04)*np.minimum(1,np.maximum(0,(15-tt)/.6))
    stereo=np.column_stack([left,right])*fade[:,None]
    stereo=np.tanh(stereo*1.20)
    stereo*=.92/max(1,np.max(np.abs(stereo)))
    pcm=(stereo*32767).astype("<i2")
    path=ROOT/"WHITE_soundtrack.wav"
    with wave.open(str(path),"wb") as wav:
        wav.setnchannels(2);wav.setsampwidth(2);wav.setframerate(sr);wav.writeframes(pcm.tobytes())
    return path


def storyboard():
    thumbs=[.99,3.38,6.03,8.53,11.16,14.00]
    sheet=Image.new("RGB",(1440,1350),(7,11,22))
    d=ImageDraw.Draw(sheet)
    d.text((26,15),"WHITE / СВОИ — MOTION FILM",font=font(26),fill=ICE)
    for i,t in enumerate(thumbs):
        im=render(t).resize((688,387),Image.Resampling.LANCZOS)
        x=24+(i%2)*712
        y=63+(i//2)*427
        sheet.paste(im,(x,y))
        d.text((x,y+393),f"{t:05.2f} s  /  {SCENE_NAMES[i]}",font=font(16,"mono"),fill=CYAN)
    sheet.save(ROOT/"WHITE_storyboard.jpg",quality=94)
    for i,t in enumerate(thumbs):
        render(t).save(ROOT/"frames"/f"scene_{i+1:02d}.jpg",quality=95)
    render(14).save(ROOT/"WHITE_poster.jpg",quality=96)


def video(preview=False):
    ffmpeg=imageio_ffmpeg.get_ffmpeg_exe()
    audio=make_audio()
    fps=30 if preview else FPS
    dims=(1280,720) if preview else (W,H)
    target=ROOT/("WHITE_preview.mp4" if preview else "WHITE_15s_1080p.mp4")
    logpath=ROOT/("preview_encode.log" if preview else "encode.log")
    cmd=[ffmpeg,"-hide_banner","-y","-f","rawvideo","-vcodec","rawvideo","-pix_fmt","rgb24","-s",f"{dims[0]}x{dims[1]}","-r",str(fps),"-i","-","-i",str(audio),"-c:v","libx264","-preset","fast","-crf","18" if preview else "17","-pix_fmt","yuv420p","-c:a","aac","-b:a","256k","-ar","48000","-t","15","-movflags","+faststart","-metadata","title=WHITE / СВОИ","-metadata","comment=Original motion design and electronic sound design. Concept UI.",str(target)]
    with open(logpath,"wb") as log:
        proc=subprocess.Popen(cmd,stdin=subprocess.PIPE,stderr=log,creationflags=subprocess.CREATE_NO_WINDOW)
        start=time.time()
        try:
            for i in range(fps*DURATION):
                im=render(i/fps)
                if preview:im=im.resize(dims,Image.Resampling.LANCZOS)
                proc.stdin.write(im.tobytes())
                if i%fps==0:print(f"Render {i//fps:02d}/15 s | {time.time()-start:.1f} s elapsed",flush=True)
            proc.stdin.close()
            code=proc.wait()
            if code:raise RuntimeError(logpath.read_text(errors="replace")[-5000:])
        except BaseException:
            proc.kill();raise
    print(f"Finished: {target} ({target.stat().st_size/1024/1024:.2f} MB)",flush=True)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--stills",action="store_true")
    parser.add_argument("--preview",action="store_true")
    args=parser.parse_args()
    (ROOT/"assets").mkdir(exist_ok=True)
    (ROOT/"frames").mkdir(exist_ok=True)
    dst=ROOT/"assets"/"WHITE-android-dark-1024.png"
    if not dst.exists():shutil.copy2("C:/Users/Andriianov/Desktop/WHITE-android-dark-1024.png",dst)
    storyboard()
    if not args.stills:video(args.preview)


if __name__=="__main__":main()
