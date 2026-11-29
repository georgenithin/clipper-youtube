"use client";

import React, { useEffect, useId, useRef, useState } from "react";
import { Loader2, Music, Pause, Play, Trash2, Upload, Volume2, X } from "lucide-react";
import type { AudioTrack, Clip } from "@/lib/types";
import {
  applyClipAudio,
  audioStreamUrl,
  deleteAudioTrack,
  formatDuration,
  listAudioTracks,
  uploadAudioTrack,
} from "@/lib/api";
import { useToast } from "./ToastProvider";

interface AudioMixerModalProps {
  clip: Clip | null;
  onClose: () => void;
  onUpdated: (clip: Clip) => void;
}

export function AudioMixerModal({ clip, onClose, onUpdated }: AudioMixerModalProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const titleId = useId();
  const { toast } = useToast();

  const [tracks, setTracks] = useState<AudioTrack[]>([]);
  const [selectedId, setSelectedId] = useState<string>("");
  const [playingId, setPlayingId] = useState<string | null>(null);
  const [volumePct, setVolumePct] = useState(22);
  const [offsetSec, setOffsetSec] = useState(0);
  const [muteOriginal, setMuteOriginal] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [applying, setApplying] = useState(false);

  const stopPreview = () => {
    if (audioRef.current) {
      audioRef.current.pause();
      audioRef.current = null;
    }
    setPlayingId(null);
  };

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (clip) {
      listAudioTracks()
        .then((list) => {
          setTracks(list);
          const existing = clip.metadata.audio_track;
          if (existing && list.some((t) => t.id === existing.track_id)) {
            setSelectedId(existing.track_id);
            setVolumePct(Math.round(existing.volume * 100));
            setOffsetSec(existing.start_offset_sec);
            setMuteOriginal(existing.mute_original);
          } else if (list.length > 0) {
            setSelectedId(list[0].id);
          }
        })
        .catch(() => setTracks([]));
      if (!dialog.open) dialog.showModal();
    } else if (dialog.open) {
      stopPreview();
      dialog.close();
    }
  }, [clip]);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog || "closedBy" in HTMLDialogElement.prototype) return;
    let pressedOutside = false;
    const outside = (e: PointerEvent) => {
      const r = dialog.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    const onDown = (e: PointerEvent) => {
      pressedOutside = outside(e);
    };
    const onUp = (e: PointerEvent) => {
      if (pressedOutside && outside(e)) dialog.close();
    };
    dialog.addEventListener("pointerdown", onDown);
    dialog.addEventListener("pointerup", onUp);
    return () => {
      dialog.removeEventListener("pointerdown", onDown);
      dialog.removeEventListener("pointerup", onUp);
    };
  }, []);

  const handleClose = () => {
    stopPreview();
    if (dialogRef.current) dialogRef.current.returnValue = "";
    onClose();
  };

  const togglePlay = (track: AudioTrack) => {
    if (playingId === track.id) {
      stopPreview();
      return;
    }
    stopPreview();
    const audio = new Audio(audioStreamUrl(track.id));
    audio.onended = () => setPlayingId(null);
    audio.play().catch(() => toast("Could not preview audio track", "error"));
    audioRef.current = audio;
    setPlayingId(track.id);
  };

  const handleUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0];
    if (!f) return;
    setUploading(true);
    try {
      const created = await uploadAudioTrack(f);
      setTracks((prev) => [created, ...prev]);
      setSelectedId(created.id);
      toast(`Added "${created.name}" to Audio Library`, "success");
    } catch (err) {
      toast(err instanceof Error ? err.message : "Audio upload failed", "error");
    } finally {
      setUploading(false);
      e.target.value = "";
    }
  };

  const handleDeleteTrack = async (id: string) => {
    if (playingId === id) stopPreview();
    try {
      await deleteAudioTrack(id);
      setTracks((prev) => {
        const next = prev.filter((t) => t.id !== id);
        if (selectedId === id) setSelectedId(next[0]?.id || "");
        return next;
      });
      toast("Removed audio track", "info");
    } catch (err) {
      toast(err instanceof Error ? err.message : "Delete failed", "error");
    }
  };

  const selectedTrack = tracks.find((t) => t.id === selectedId) || null;

  const handleApply = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!clip || !selectedId) {
      toast("Select or upload an audio track first", "error");
      return;
    }
    stopPreview();
    setApplying(true);
    try {
      const updated = await applyClipAudio(clip.id, {
        track_id: selectedId,
        music_volume: volumePct / 100,
        start_offset_sec: offsetSec,
        mute_original: muteOriginal,
      });
      onUpdated(updated);
      toast(`Applied "${selectedTrack?.name || "audio"}" to Clip #${clip.rank}!`, "success");
      dialogRef.current?.close();
    } catch (err) {
      toast(err instanceof Error ? err.message : "Failed to apply audio", "error");
    } finally {
      setApplying(false);
    }
  };

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      onClose={handleClose}
      className="cf-modal"
      {...({ closedby: "any" } as Record<string, string>)}
    >
      <div className="flex items-center justify-between border-b border-white/10 px-5 py-4">
        <div className="flex items-center gap-2.5">
          <span className="flex h-8 w-8 items-center justify-center rounded-lg bg-amber-500/15 text-amber-400">
            <Music className="h-4 w-4" />
          </span>
          <h1 id={titleId} className="text-base font-semibold text-white">
            Add Music / Audio {clip ? `— Clip #${clip.rank}` : ""}
          </h1>
        </div>
        <button
          type="button"
          onClick={() => dialogRef.current?.close()}
          aria-label="Close audio mixer"
          className="rounded-lg p-1.5 text-slate-400 hover:bg-white/10 hover:text-white"
        >
          <X className="h-4 w-4" />
        </button>
      </div>

      <form onSubmit={handleApply} className="overflow-y-auto p-5 space-y-5">
        {/* Upload New Track */}
        <div className="flex items-center justify-between gap-3 rounded-xl border border-dashed border-white/15 bg-[#0b0d14] p-3.5">
          <div className="text-xs text-slate-300">
            <p className="font-semibold text-white">Your Audio Library</p>
            <p className="text-slate-400">Upload MP3, WAV, or M4A tracks to reuse on any Short/Reel.</p>
          </div>
          <label className="inline-flex items-center gap-1.5 rounded-lg bg-white/10 px-3 py-1.5 text-xs font-semibold text-white hover:bg-white/15 cursor-pointer shrink-0">
            {uploading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Upload className="h-3.5 w-3.5" />}
            <span>{uploading ? "Uploading..." : "Upload Song"}</span>
            <input
              type="file"
              accept="audio/*,.mp3,.wav,.m4a,.aac,.ogg"
              onChange={handleUpload}
              disabled={uploading}
              className="sr-only"
            />
          </label>
        </div>

        {/* Track List */}
        {tracks.length === 0 ? (
          <p className="rounded-xl border border-white/[0.06] bg-[#0b0d14] p-6 text-center text-xs text-slate-400">
            No tracks yet. Click <strong>Upload Song</strong> above to add your first beat or soundtrack.
          </p>
        ) : (
          <div className="max-h-44 overflow-y-auto space-y-1.5">
            {tracks.map((t) => {
              const active = t.id === selectedId;
              return (
                <div
                  key={t.id}
                  onClick={() => {
                    setSelectedId(t.id);
                    setOffsetSec(0);
                  }}
                  className={`flex items-center justify-between gap-2 rounded-xl border px-3 py-2 cursor-pointer transition-colors ${
                    active
                      ? "border-amber-400/60 bg-amber-500/10"
                      : "border-white/[0.06] bg-[#0d0f16] hover:border-white/15"
                  }`}
                >
                  <div className="flex items-center gap-2.5 min-w-0">
                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        togglePlay(t);
                      }}
                      aria-label={playingId === t.id ? `Pause ${t.name}` : `Play ${t.name}`}
                      className="flex h-7 w-7 items-center justify-center rounded-full bg-white/10 text-white hover:bg-amber-500/30 shrink-0"
                    >
                      {playingId === t.id ? <Pause className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5" />}
                    </button>
                    <div className="min-w-0">
                      <p className="truncate text-xs font-medium text-white">{t.name}</p>
                      <p className="text-[11px] text-slate-400">{formatDuration(t.duration_sec)}</p>
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={(e) => {
                      e.stopPropagation();
                      handleDeleteTrack(t.id);
                    }}
                    aria-label={`Delete ${t.name}`}
                    className="rounded-md p-1 text-slate-500 hover:bg-rose-500/15 hover:text-rose-400"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              );
            })}
          </div>
        )}

        {/* Mix Controls */}
        {selectedTrack && (
          <div className="rounded-xl border border-white/10 bg-[#0d0f16] p-4 space-y-4">
            <div className="space-y-1.5">
              <div className="flex items-center justify-between text-xs">
                <label htmlFor="aud-vol" className="inline-flex items-center gap-1.5 text-slate-300">
                  <Volume2 className="h-3.5 w-3.5 text-amber-400" />
                  Music Volume
                </label>
                <span className="font-mono text-white">{volumePct}%</span>
              </div>
              <input
                id="aud-vol"
                type="range"
                min={5}
                max={100}
                value={volumePct}
                onChange={(e) => setVolumePct(Number(e.target.value))}
                className="w-full cursor-pointer"
              />
            </div>

            <div className="space-y-1.5">
              <div className="flex items-center justify-between text-xs">
                <label htmlFor="aud-offset" className="text-slate-300">
                  Start Song At (beat drop offset)
                </label>
                <span className="font-mono text-white">{formatDuration(offsetSec)}</span>
              </div>
              <input
                id="aud-offset"
                type="range"
                min={0}
                max={Math.max(0, Math.floor(selectedTrack.duration_sec - 5))}
                step={1}
                value={offsetSec}
                onChange={(e) => setOffsetSec(Number(e.target.value))}
                className="w-full cursor-pointer"
              />
            </div>

            <label className="inline-flex items-center gap-2 text-xs text-slate-200 cursor-pointer">
              <input
                type="checkbox"
                checked={muteOriginal}
                onChange={(e) => {
                  setMuteOriginal(e.target.checked);
                  if (e.target.checked && volumePct < 60) setVolumePct(85);
                }}
                className="h-4 w-4 rounded"
              />
              <span>Mute original video voice (replace completely with song)</span>
            </label>
          </div>
        )}

        <div className="flex items-center justify-end gap-2.5 border-t border-white/10 pt-4">
          <button
            type="button"
            onClick={() => dialogRef.current?.close()}
            className="rounded-lg border border-white/10 px-4 py-2 text-sm font-medium text-slate-300 hover:bg-white/5"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={applying || !selectedId}
            className="inline-flex items-center gap-2 rounded-lg bg-amber-500 px-4 py-2 text-sm font-semibold text-slate-950 hover:bg-amber-400 disabled:opacity-45 shadow-lg"
          >
            {applying ? (
              <>
                <Loader2 className="h-4 w-4 animate-spin" />
                Mixing Audio...
              </>
            ) : (
              <>
                <Music className="h-4 w-4" />
                Apply Audio
              </>
            )}
          </button>
        </div>
      </form>
    </dialog>
  );
}
