#!/bin/zsh
# RADS fake live cameras: mediamtx RTSP server + one ffmpeg publisher per clip (looped, real time, codec copy).
#   scripts/fake_cameras.sh start            server + both cameras  -> rtsp://127.0.0.1:8554/cam1, /cam2
#   scripts/fake_cameras.sh stop             stop everything
#   scripts/fake_cameras.sh status           what is running
#   scripts/fake_cameras.sh stop-cam 1       "unplug" camera 1 (stop its publisher only)
#   scripts/fake_cameras.sh start-cam 1      "plug it back in"
# Settings (environment variables):
#   RADS_CLIPS_DIR      folder with the two clips (default: ./clips/ in the repository; not in git)
#   RADS_CLIP1_FILE     camera 1's clip file name (default 20261109230051844.mp4)
#   RADS_CLIP2_FILE     camera 2's clip file name (default 20261109231027407.mp4)
#   RADS_TOOLS_DIR      folder with bin/mediamtx and bin/ffmpeg (default ~/rads_tools); if a program is not
#                       there, the one on PATH is used
#   RADS_MEDIAMTX_CONF  mediamtx settings (default scripts/fake_cameras.mediamtx.yml: RTSP over TCP on 127.0.0.1 only)
#   RADS_CAMS_STATE_DIR logs, pids and mediamtx's working folder (default ./logs/fake_cameras/ in the repository)
SELF=${0:A}
ROOT=${SELF:h:h}
TOOLS=${RADS_TOOLS_DIR:-$HOME/rads_tools}
L=${RADS_CAMS_STATE_DIR:-$ROOT/logs/fake_cameras}; mkdir -p $L
cd $L   # mediamtx writes files (e.g. certificates) to the current folder: keep them here
CLIPS=${RADS_CLIPS_DIR:-$ROOT/clips}
CLIP1=$CLIPS/${RADS_CLIP1_FILE:-20261109230051844.mp4}
CLIP2=$CLIPS/${RADS_CLIP2_FILE:-20261109231027407.mp4}
tool() { [[ -x $TOOLS/bin/$1 ]] && print $TOOLS/bin/$1 || command -v $1 || print $1 }
MEDIAMTX=$(tool mediamtx)
FFMPEG=$(tool ffmpeg)
MEDIAMTX_CONF=${RADS_MEDIAMTX_CONF:-$ROOT/scripts/fake_cameras.mediamtx.yml}

alive() { [[ -f $L/$1.pid ]] && kill -0 $(<$L/$1.pid) 2>/dev/null }
detach() {  # detach(name, cmd...): own session, survives the terminal; pid -> <state dir>/name.pid
  local name=$1; shift
  print "===== $(date '+%F %T') start: $*" >> $L/$name.log
  perl -MPOSIX -e 'POSIX::setsid(); exec @ARGV or die "exec: $!"' -- "$@" >> $L/$name.log 2>&1 < /dev/null &
  print $! > $L/$name.pid
}
stop_one() {
  alive $1 || { rm -f $L/$1.pid; return }
  local p=$(<$L/$1.pid); kill $p
  for i in {1..30}; do kill -0 $p 2>/dev/null || break; sleep 0.1; done
  kill -0 $p 2>/dev/null && kill -9 $p
  rm -f $L/$1.pid; print "stopped $1"
}
start_server() {
  alive mediamtx && return
  detach mediamtx $MEDIAMTX $MEDIAMTX_CONF
  for i in {1..50}; do nc -z 127.0.0.1 8554 2>/dev/null && { print "mediamtx on rtsp://127.0.0.1:8554"; return }; sleep 0.1; done
  print "mediamtx did not start, see $L/mediamtx.log"; exit 1
}
start_cam() {
  local n=$1 clip=${(P)${:-CLIP$1}}
  [[ -f $clip ]] || { print "no clip $clip (set RADS_CLIPS_DIR)"; exit 1 }
  alive cam$n && { print "cam$n already running"; return }
  detach cam$n $FFMPEG -hide_banner -nostdin -loglevel warning -re -stream_loop -1 -i $clip \
      -map 0:v:0 -c copy -f rtsp -rtsp_transport tcp rtsp://127.0.0.1:8554/cam$n
  print "cam$n publishing $(basename $clip) -> rtsp://127.0.0.1:8554/cam$n"
}
case $1 in
  start)     start_server; start_cam 1; start_cam 2 ;;
  stop)      stop_one cam1; stop_one cam2; stop_one mediamtx ;;
  start-cam) start_server; start_cam ${2:?camera number} ;;
  stop-cam)  stop_one cam${2:?camera number} ;;
  status)    for x in mediamtx cam1 cam2; do alive $x && print "$x running (pid $(<$L/$x.pid))" || print "$x stopped"; done ;;
  *)         sed -n '2,15p' $SELF; exit 1 ;;
esac
