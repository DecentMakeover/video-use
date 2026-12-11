"""Lower-storage entrypoint for the canonical renderer; exact video/PCM segments.

Uses original camera video plus canonical, audio-only sync caches. Composites
the two independent concat streams directly to AAC/H264 delivery. It never writes
a full synced video, base movie or pre-normalization movie. Fresh per-range caches
can be released only after encoded progress has passed them and ffmpeg closed them.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from decimal import Decimal
from fractions import Fraction
import render as core


def sha(p):
    h = hashlib.sha256()
    with Path(p).open('rb') as f:
        for b in iter(lambda: f.read(4 << 20), b''): h.update(b)
    return h.hexdigest()


def run(cmd):
    p = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if p.returncode:
        raise RuntimeError(p.stderr.decode(errors='replace')[-6000:])


def identity(p):
    s = p.stat()
    return {'path': str(p.resolve()), 'bytes': s.st_size, 'mtime_ns': s.st_mtime_ns}


def prepare_audio(edl, root, cache):
    """Same filter math as sync_cameras.build, without duplicating camera video."""
    spec = edl.get('external_audio', {})
    if not spec: return {}
    master = core.resolve_path(spec['master'], root)
    result = {}
    for name, c in spec['cameras'].items():
        path = cache / f'{name}.aligned.wav'
        receipt = path.with_suffix('.json')
        key = {'master': identity(master), 'mapping': c}
        if not (path.exists() and receipt.exists() and json.loads(receipt.read_text()) == key):
            scale, offset, dur = float(c['scale']), float(c['offset_s']), float(c['duration_s'])
            tempo = '' if abs(scale - 1) < 1e-9 else f'atempo={scale:.9f},'
            if offset >= 0:
                af = f'atrim=start={offset:.6f},asetpts=PTS-STARTPTS,{tempo}atrim=duration={dur:.3f}'
                cmd = ['ffmpeg','-y','-v','error','-i',str(master),'-map','0:a:0','-af',af]
            else:
                fc = (f'anullsrc=r=48000:cl=stereo:d={-offset/scale:.6f}[sil];'
                      + ('[0:a:0]anull[m];' if not tempo else f'[0:a:0]atempo={scale:.9f}[m];')
                      + f'[sil][m]concat=n=2:v=0:a=1,atrim=duration={dur:.3f}[a]')
                cmd = ['ffmpeg','-y','-v','error','-i',str(master),'-filter_complex',fc,'-map','[a]']
            print('Preparing audio-only sync cache:', name, flush=True)
            temp = path.with_name(path.stem+'.building.wav')
            run(cmd + ['-c:a','pcm_s24le','-ar','48000','-ac','2',str(temp)])
            temp.replace(path)
            receipt.write_text(json.dumps(key))
        result[name] = path
    return result


def open_files(pid):
    p = subprocess.run(['/usr/sbin/lsof','-p',str(pid),'-Fn'],capture_output=True,text=True)
    if p.returncode != 0: return None
    return {str(Path(line[1:]).resolve()) for line in p.stdout.splitlines() if line.startswith('n/')}


def progress_seconds(stats, rate):
    try:
        return min(float(stats.get('out_time_us', 'N/A'))/1e6, float(stats.get('frame', 'N/A'))/float(rate))
    except (ValueError, TypeError):
        return None


def releasable(segments, ends, safe_seconds, opened):
    if opened is None: return []
    return [p for paths, end in zip(segments, ends) if end < safe_seconds
            for p in (paths.video, paths.audio) if str(p.resolve()) not in opened and p.exists()]


def measure_audio_loudness(audio_list, tp=None):
    """Canonical loudnorm pass 1 over the assembled PCM concat, not a prenorm movie.

    The canonical renderer measures a full prenorm video; this path measures the
    identical audio program directly, so delivery loudness normalisation costs no
    extra full-size intermediate. Returns the same measurement dict.
    """
    filter_str = (f'loudnorm=I={core.LOUDNORM_I}:TP={core.LOUDNORM_TP if tp is None else tp}'
                  f':LRA={core.LOUDNORM_LRA}:print_format=json')
    cmd = ['ffmpeg','-y','-hide_banner','-nostats','-f','concat','-safe','0',
           '-i',str(audio_list),'-af',filter_str,'-vn','-f','null','-']
    proc = subprocess.run(cmd, capture_output=True, text=True)
    stderr = proc.stderr
    start, end = stderr.rfind('{'), stderr.rfind('}')
    if start == -1 or end <= start: return None
    try: data = json.loads(stderr[start:end+1])
    except json.JSONDecodeError: return None
    if not {'input_i','input_tp','input_lra','input_thresh','target_offset'}.issubset(data): return None
    return data


def loudnorm_filter(m, tp=None):
    """tp overrides the PRE-encode true-peak ceiling.

    The renderer targets -1.0 dBTP before the AAC encode, but AAC can overshoot it
    (this episode's previous master delivered +0.1 dBTP, finding V3-m1). Aiming the
    pre-encode ceiling lower leaves the encoder headroom; the DELIVERED file is
    still the thing that has to be measured. Default is unchanged.
    """
    return (f"loudnorm=I={core.LOUDNORM_I}:TP={core.LOUDNORM_TP if tp is None else tp}"
            f":LRA={core.LOUDNORM_LRA}"
            f":measured_I={m['input_i']}:measured_TP={m['input_tp']}"
            f":measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}"
            f":offset={m['target_offset']}:linear=true")


def video_encoder_args(encoder='libx264', bitrate='24M'):
    # Delivery composite encoder. libx264 is the historical default; vt_h264 is Apple
    # VideoToolbox H.264, chosen by the user on 2026-09-30 after a blind side-by-side on
    # the Srikanth sample (x264 fast CRF18 VMAF 99.1, 140 s; VT 24M VMAF 97.0, 36 s; "i
    # don't see any difference"). allow_sw 0: never silently fall back to software.
    if encoder == 'libx264':
        return ['-c:v','libx264','-preset','fast','-crf','18','-pix_fmt','yuv420p']
    if encoder == 'vt_h264':
        rate = int(bitrate.rstrip('Mm'))
        return ['-c:v','h264_videotoolbox','-b:v',f'{rate}M','-maxrate',f'{rate*4//3}M',
                '-bufsize',f'{rate*2}M','-allow_sw','0','-pix_fmt','yuv420p']
    raise SystemExit(f'unknown --video-encoder {encoder}')


def compose(segments, schedule, edl, root, output, cache, release=True, loudnorm=False,
            loudnorm_tp=None, audio_bitrate='192k', video_encoder='libx264', video_bitrate='24M'):
    video_list, audio_list = cache/'video.ffconcat', cache/'audio.ffconcat'
    core._write_concat_list(video_list, [p.video for p in segments])
    core._write_concat_list(audio_list, [p.audio for p in segments])
    inputs = ['-f','concat','-safe','0','-i',str(video_list),
              '-f','concat','-safe','0','-i',str(audio_list)]
    rate = schedule.fps
    filters = []; current = '[0:v]'
    fps_num, fps_den = core._as_fraction(rate).numerator, core._as_fraction(rate).denominator
    for index, ov in enumerate(edl.get('overlays', []), start=2):
        inputs += ['-i',str(core.resolve_path(ov['file'], root))]
        # Frame-exact overlay windows (Srikanth 2026-10-01): formatting the snapped start as '%.9f' seconds rounded
        # 47.9666... UP, so 'gte(t,47.966666667)' was false on frame 1439 and a fully visible body frame flashed before
        # the body transition. Window edges now sit half a frame before the first/after the last overlaid frame, so
        # float rounding cannot move them. ('n' is not usable here: it restarts inside the concat-demuxer input.)
        a = core._round_fraction(core._as_fraction(ov['start_in_output'])*rate)
        b = core._round_fraction((core._as_fraction(ov['start_in_output'])+core._as_fraction(ov['duration']))*rate)
        filters.append(f'[{index}:v]setpts=PTS-STARTPTS+({a}*{fps_den})/({fps_num}*TB)[a{index}]')
        nxt = f'[v{index}]'
        lo, hi = Fraction(2*a-1, 2)/rate, Fraction(2*b-1, 2)/rate
        filters.append(f"{current}[a{index}]overlay=enable='gte(t,{float(lo):.9f})*lt(t,{float(hi):.9f})'{nxt}")
        current = nxt
    if not filters:
        filters.append('[0:v]null[outv]')
    else:
        filters.append(f'{current}null[outv]')
    audio_filter = []
    if loudnorm:
        print('Loudnorm pass 1: measuring assembled audio program', flush=True)
        measurement = measure_audio_loudness(audio_list, loudnorm_tp)
        if measurement is None:
            raise RuntimeError('loudnorm measurement failed; refusing to deliver unnormalised audio')
        print('  measured: I={input_i} LUFS TP={input_tp} LRA={input_lra}'.format(**measurement), flush=True)
        (cache/'loudnorm.json').write_text(json.dumps(
            {'measured': measurement,
             'target': {'I': core.LOUDNORM_I,
                        'TP': core.LOUDNORM_TP if loudnorm_tp is None else loudnorm_tp,
                        'LRA': core.LOUDNORM_LRA},
             'pre_encode_tp_override': loudnorm_tp, 'audio_bitrate': audio_bitrate,
             'filter': loudnorm_filter(measurement, loudnorm_tp)}, indent=2))
        audio_filter = ['-af', loudnorm_filter(measurement, loudnorm_tp)]
    cmd = ['ffmpeg','-y','-hide_banner','-nostats',*inputs,
           '-filter_complex',';'.join(filters),'-map','[outv]','-map','1:a:0',*audio_filter,
           *video_encoder_args(video_encoder, video_bitrate),
           '-c:a','aac','-b:a',audio_bitrate,'-ar','48000',
           '-fps_mode','cfr','-r',core._fps_text(rate),'-movflags','+faststart',
           '-stats_period','1','-progress','pipe:1',str(output)]
    ends=[]; frames=0
    for allocation in schedule.segments:
        frames += allocation.frame_count; ends.append(float(Fraction(frames,1)/rate))
    print('Compositing directly to delivery; no base or prenorm movie', flush=True)
    log=cache/'composite.log'; receipt=cache/'release_receipt.json'
    removed=[]; stats={}; last_check=0
    with log.open('w') as err:
        p=subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=err,text=True)
        try:
            for line in p.stdout:
                key, sep, value=line.strip().partition('=')
                if sep: stats[key]=value
                if key=='progress':
                    seconds=progress_seconds(stats,rate)
                    if seconds is None: continue
                    (cache/'progress.json').write_text(json.dumps(stats))
                    if release and time.monotonic()-last_check>5:
                        last_check=time.monotonic(); opened=open_files(p.pid)
                        for path in releasable(segments,ends,seconds-30,opened):
                            removed.append({'path':str(path),'bytes':path.stat().st_size})
                            path.unlink()
                        receipt.write_text(json.dumps({'removed':removed,'policy':'past encoded progress by 30 seconds and closed by ffmpeg'}))
            code=p.wait()
        except BaseException:
            p.terminate();p.wait();raise
        finally:
            p.stdout.close()
    if code: raise RuntimeError(f'composite exit {code}: '+log.read_text()[-6000:])
    # Remaining segment caches are retained until the outer render receipt/QC succeeds.


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('edl',type=Path);ap.add_argument('-o','--output',required=True,type=Path)
    ap.add_argument('--fps',default='30');ap.add_argument('--long-edge',type=int,default=3840)
    ap.add_argument('--crf',type=int,default=19);ap.add_argument('--no-subtitles',action='store_true')
    ap.add_argument('--video-encoder',choices=('libx264','vt_h264'),default='libx264',
        help='delivery composite encoder (segments stay libx264); vt_h264 = VideoToolbox, house choice 2026-09-30')
    ap.add_argument('--video-bitrate',default='24M',help='VideoToolbox target bitrate, e.g. 24M')
    ap.add_argument('--segment-encoder',choices=('libx264','vt_h264'),default='libx264',
        help='per-range segment encoder; vt_h264 = VideoToolbox (house choice 2026-09-30: 60M, ~2.2x faster overall)')
    ap.add_argument('--segment-bitrate',default='60M',help='VideoToolbox segment bitrate, e.g. 60M')
    ap.add_argument('--no-loudnorm',action='store_true');ap.add_argument('--keep-segments',action='store_true')
    ap.add_argument('--audio-loudnorm-two-pass',action='store_true',
                    help='canonical measured loudnorm, measured on the PCM concat (no prenorm movie)')
    ap.add_argument('--loudnorm-tp',type=float,default=None,
                    help='override the PRE-encode true-peak ceiling (default %.1f dBTP). '
                         'Lower it when the AAC encode overshoots the delivery target; '
                         'the delivered file must still be measured.' % core.LOUDNORM_TP)
    ap.add_argument('--audio-bitrate',default='192k',
                    help='delivery AAC bitrate (default 192k); a higher rate overshoots less')
    args=ap.parse_args()
    if not args.no_subtitles:
        ap.error('Lower-storage path requires --no-subtitles; retain the SRT sidecar')
    if args.no_loudnorm == args.audio_loudnorm_two_pass:
        ap.error('pass exactly one of --no-loudnorm or --audio-loudnorm-two-pass')
    root=args.edl.resolve().parent
    edl=json.loads(args.edl.read_text(),parse_float=Decimal)
    # Mapping JSON is plain floats for immutable cache keys.
    spec=json.loads(args.edl.read_text())
    key=hashlib.sha256((sha(args.edl)+sha(__file__)+sha(core.__file__)+str(args.fps)+str(args.long_edge)+str(args.crf)+str(args.audio_loudnorm_two_pass)+str(args.loudnorm_tp)+str(args.audio_bitrate)).encode()).hexdigest()[:16]
    cache=root/'low_storage_cache'/key;cache.mkdir(parents=True,exist_ok=True)
    inputs={name:identity(core.resolve_path(value,root)) for name,value in edl['sources'].items()}
    if spec.get('external_audio'):inputs['master_audio']=identity(core.resolve_path(spec['external_audio']['master'],root))
    binding=cache/'inputs.json'
    if binding.exists() and json.loads(binding.read_text())!=inputs:
        raise ValueError('Source identity changed; do not reuse caches')
    binding.write_text(json.dumps(inputs))
    audio=prepare_audio(spec,root,cache)
    schedule=core.build_render_schedule(edl['ranges'],core._as_fraction(args.fps))
    grade=core.resolve_grade_filter(edl.get('grade'))
    if grade=='__AUTO__':raise ValueError('Use explicit frozen grade filters for this path')
    segments=[]
    for i,(r,allocation) in enumerate(zip(edl['ranges'],schedule.segments)):
        video=cache/f'seg_{i:04d}.mp4';pcm=cache/f'seg_{i:04d}.wav';meta=cache/f'seg_{i:04d}.json'
        reusable=False
        if video.exists() and pcm.exists() and meta.exists():
            saved=json.loads(meta.read_text());reusable=saved=={'video':sha(video),'audio':sha(pcm)}
        print(f'Segment {i+1}/{len(schedule.segments)}'+(' cached' if reusable else ''),flush=True)
        if not reusable:
            core.extract_segment(core.resolve_path(edl['sources'][r['source']],root),float(r['start']),
                float(r['end']-r['start']),grade,video,fps=args.fps,crf=args.crf,
                video_args=(video_encoder_args('vt_h264',args.segment_bitrate) if args.segment_encoder=='vt_h264' else None),
                fade_in=float(r.get('fade_in',0)),fade_out=float(r.get('fade_out',0)),
                long_edge=args.long_edge,frame_count=allocation.frame_count,sample_count=allocation.sample_count,
                audio_out_path=pcm,audio_source=audio.get(r['source']))
            meta.write_text(json.dumps({'video':sha(video),'audio':sha(pcm)}))
        segments.append(core.SegmentPaths(video,pcm))
    # These are private, reproducible audio caches; EDL authority is raw master + mapping.
    for path in audio.values():path.unlink()
    compose(segments,schedule,edl,root,args.output,cache,release=not args.keep_segments,
            loudnorm=args.audio_loudnorm_two_pass,loudnorm_tp=args.loudnorm_tp,
            audio_bitrate=args.audio_bitrate,video_encoder=args.video_encoder,video_bitrate=args.video_bitrate)


if __name__=='__main__':main()

