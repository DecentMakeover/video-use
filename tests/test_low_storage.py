import importlib.util,json,sys,tempfile,unittest,subprocess
from pathlib import Path
from fractions import Fraction
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'helpers'))
import render as core
import low_storage as low

def ff(*args):
    low.run(['ffmpeg','-y','-v','error',*map(str,args)])

def pcm(path):
    return subprocess.check_output(['ffmpeg','-v','error','-i',str(path),'-map','0:a:0','-f','s24le','-acodec','pcm_s24le','-'])

def frames(path):
    return subprocess.check_output(['ffmpeg','-v','error','-i',str(path),'-map','0:v:0','-f','framemd5','-']).splitlines()

class LowStorageTest(unittest.TestCase):
    def test_unavailable_progress_never_triggers_deletion(self):
        self.assertIsNone(low.progress_seconds({'out_time_us':'N/A','frame':'1425'},30))
        self.assertIsNone(low.progress_seconds({},30))
        self.assertEqual(low.progress_seconds({'out_time_us':'2000000','frame':'30'},30),1.0)

    def test_closed_past_segments_only(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);v=root/'video';a=root/'audio';v.touch();a.touch()
            pairs=[core.SegmentPaths(v,a)]
            self.assertEqual(low.releasable(pairs,[2],1,set()),[])
            self.assertEqual(low.releasable(pairs,[2],3,None),[])
            self.assertEqual(low.releasable(pairs,[2],3,{str(v.resolve())}),[a])
            self.assertEqual(set(low.releasable(pairs,[2],3,set())),{v,a})

    def test_external_audio_and_direct_composite_match_legacy(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);cache=root/'cache';cache.mkdir()
            raw=root/'raw.mp4';master=root/'master.wav'
            ff('-f','lavfi','-i','testsrc2=size=320x180:rate=30:duration=8',
               '-c:v','libx264','-preset','ultrafast','-pix_fmt','yuv420p',raw)
            ff('-f','lavfi','-i','aevalsrc=sin(2*PI*(220*t+10*t*t)):s=48000:d=8',
               '-ac','2','-c:a','pcm_s24le',master)
            spec={'external_audio':{'master':str(master),'cameras':{'cam':{'scale':1.001,'offset_s':-0.25,'duration_s':8}}}}
            aligned=low.prepare_audio(spec,root,cache)['cam']
            reference=root/'synced.mov'
            ff('-i',raw,'-i',aligned,'-map','0:v:0','-map','1:a:0','-c','copy',reference)
            ranges=[{'source':'cam','start':0.51,'end':0.94},
                    {'source':'cam','start':1.02,'end':1.75},
                    {'source':'cam','start':5.13,'end':6.24}]
            schedule=core.build_render_schedule(ranges,Fraction(30))
            separate=[];legacy=[]
            for i,(r,s) in enumerate(zip(ranges,schedule.segments)):
                kw=dict(fps='30',long_edge=320,frame_count=s.frame_count,sample_count=s.sample_count,
                        fade_in=.03,fade_out=.03)
                a=core.extract_segment(raw,r['start'],r['end']-r['start'],'',root/f'new{i}.mp4',audio_source=aligned,**kw)
                b=core.extract_segment(reference,r['start'],r['end']-r['start'],'',root/f'old{i}.mp4',**kw)
                self.assertEqual(pcm(a.audio),pcm(b.audio))
                self.assertEqual(frames(a.video),frames(b.video))
                separate.append(a);legacy.append(b)
            base=root/'base.mov';core.concat_segments(legacy,base,root)
            ov=root/'overlay.mp4'
            ff('-f','lavfi','-i','color=c=red:s=320x180:r=30:d=1','-c:v','libx264',ov)
            edl={'overlays':[{'file':str(ov),'start_in_output':.3,'duration':.4}]}
            comp=root/'oldcomp.mov';oldout=root/'legacy.mp4'
            core.build_final_composite(base,edl['overlays'],None,comp,root,fps='30')
            core.encode_aac_once(comp,oldout)
            newout=root/'direct.mp4'
            low.compose(separate,schedule,edl,root,newout,cache,release=False)
            self.assertEqual(frames(newout),frames(oldout))
            self.assertEqual(pcm(newout),pcm(oldout))
            self.assertFalse((cache/'base.mov').exists())

    def test_measured_loudnorm_lifts_quiet_delivery_without_a_prenorm_movie(self):
        """recording-12-20260914: the source master sat at -33 LUFS and the
        lower-storage path shipped it unchanged, because canonical loudnorm lived
        on a prenorm movie this path never writes. Measuring the PCM concat gives
        the same two-pass normalisation at no storage cost."""
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);cache=root/'cache';cache.mkdir()
            raw=root/'raw.mp4';quiet=root/'quiet.wav'
            ff('-f','lavfi','-i','testsrc2=size=320x180:rate=30:duration=6',
               '-c:v','libx264','-preset','ultrafast','-pix_fmt','yuv420p',raw)
            # ~-33 LUFS speech-like tone: the same complaint class as the real master.
            ff('-f','lavfi','-i','aevalsrc=0.02*sin(2*PI*220*t):s=48000:d=6',
               '-ac','2','-c:a','pcm_s24le',quiet)
            spec={'external_audio':{'master':str(quiet),
                  'cameras':{'cam':{'scale':1.0,'offset_s':0.0,'duration_s':6}}}}
            aligned=low.prepare_audio(spec,root,cache)['cam']
            ranges=[{'source':'cam','start':0.5,'end':3.5}]
            schedule=core.build_render_schedule(ranges,Fraction(30))
            segs=[core.extract_segment(raw,0.5,3.0,'',root/'seg0.mp4',fps='30',long_edge=320,
                  frame_count=schedule.segments[0].frame_count,
                  sample_count=schedule.segments[0].sample_count,audio_source=aligned)]
            def loudness(path):
                out=subprocess.run(['ffmpeg','-hide_banner','-nostats','-i',str(path),
                                    '-af','ebur128=peak=true','-f','null','-'],
                                   capture_output=True,text=True).stderr
                return float(out.rsplit('I:',1)[1].split('LUFS')[0])
            plain=root/'plain.mp4';low.compose(segs,schedule,{},root,plain,cache,release=False)
            normalised=root/'norm.mp4'
            low.compose(segs,schedule,{},root,normalised,cache,release=False,loudnorm=True)
            self.assertLess(loudness(plain),-25.0)
            self.assertAlmostEqual(loudness(normalised),core.LOUDNORM_I,delta=1.5)
            recorded=json.loads((cache/'loudnorm.json').read_text())
            self.assertEqual(recorded['target']['I'],core.LOUDNORM_I)
            self.assertIn('measured_I',recorded['filter'])
            self.assertFalse((cache/'prenorm.mov').exists())
            self.assertFalse((cache/'base.mov').exists())

if __name__=='__main__':unittest.main()


class LoudnormCeilingTest(unittest.TestCase):
    """V3-m1: the pre-encode true-peak ceiling is overridable, default unchanged."""

    def test_override_changes_only_the_ceiling(self):
        measured = {'input_i': '-33.1', 'input_tp': '-6.7', 'input_lra': '7.0',
                    'input_thresh': '-43.2', 'target_offset': '0.0'}

        default = low.loudnorm_filter(measured)
        self.assertIn(f'TP={core.LOUDNORM_TP}', default)
        self.assertEqual(default, low.loudnorm_filter(measured, None))

        lowered = low.loudnorm_filter(measured, -2.5)
        self.assertIn('TP=-2.5', lowered)
        self.assertNotIn(f'TP={core.LOUDNORM_TP}:', lowered)
        # Everything except the ceiling is identical: the override must not
        # silently move the integrated target, the LRA or any measured value.
        for token in (f'I={core.LOUDNORM_I}', f'LRA={core.LOUDNORM_LRA}',
                      'measured_I=-33.1', 'measured_TP=-6.7', 'linear=true'):
            self.assertIn(token, lowered)
            self.assertIn(token, default)


class OverlayWindowFrameExactTest(unittest.TestCase):
    """Srikanth 2026-10-01 (V3-M1): an overlay starting on frame 29 at 30 fps was written as gte(t,0.966666667);
    29/30 printed with %.9f rounds UP, so frame 29 escaped the window and flashed the body before the fade."""

    def test_overlay_covers_exactly_its_frames_across_concat_segments(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);cache=root/'cache';cache.mkdir()
            raw=root/'raw.mp4';ov=root/'black.mp4'
            ff('-f','lavfi','-i','color=c=white:s=160x90:r=30:d=4','-f','lavfi','-i','anullsrc=r=48000:cl=stereo',
               '-t','4','-c:v','libx264','-preset','ultrafast','-pix_fmt','yuv420p','-c:a','aac',raw)
            ff('-f','lavfi','-i','color=c=black:s=160x90:r=30:d=1','-frames:v','10','-c:v','libx264','-preset','ultrafast','-pix_fmt','yuv420p',ov)
            ranges=[{'source':'cam','start':0.0,'end':29/30},{'source':'cam','start':2.0,'end':3.0}]
            schedule=core.build_render_schedule(ranges,Fraction(30))
            segs=[core.extract_segment(raw,r['start'],r['end']-r['start'],'',root/f'seg{i}.mp4',fps='30',long_edge=160,
                                       frame_count=s.frame_count,sample_count=s.sample_count)
                  for i,(r,s) in enumerate(zip(ranges,schedule.segments))]
            out=root/'out.mp4'
            low.compose(segs,schedule,{'overlays':[{'file':str(ov),'start_in_output':29/30,'duration':10/30}]},root,out,cache,release=False)
            gray=subprocess.check_output(['ffmpeg','-v','error','-i',str(out),'-vf','format=gray','-f','rawvideo','-'])
            n=160*90;means=[sum(gray[i*n:(i+1)*n])/n for i in range(len(gray)//n)]
            self.assertGreater(means[28],200)
            for f in range(29,39):
                self.assertLess(means[f],40,f'frame {f} escaped the overlay window')
            self.assertGreater(means[39],200)
