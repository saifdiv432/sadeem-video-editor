Name:           sadeem-video-editor
Version:        %{?pkg_version}%{!?pkg_version:1.0.3}
Release:        1
Summary:        Sadeem Video Editor — Native GTK4 + Libadwaita Non-Linear Video Editor
License:        GPL-3.0-or-later
URL:            https://github.com/saifdiv432/sadeem-video-editor
Source0:        %{name}-%{version}.tar.gz
BuildArch:      noarch

Requires:       python3
Requires:       python3-gobject
Requires:       gtk4
Requires:       libadwaita
Requires:       python3-cairo
Requires:       python3-pillow
Requires:       hicolor-icon-theme
Requires:       (ffmpeg or ffmpeg-free)
Requires:       gstreamer1-plugins-base
Requires:       gstreamer1-plugins-good
Requires:       gstreamer1-plugins-bad-free
Recommends:     gstreamer1-plugin-libav

%description
Sadeem Video Editor (محرر فيديو سديم) is a fast, native GTK4 + Libadwaita
non-linear video editor backed by FFmpeg, featuring multi-window editing,
timeline splitting, lossless stream-copy trimming, per-segment speed control,
timed Cairo vector annotations, temporal blur regions, audio mixing/muting,
and MP4/GIF export across Fedora Silverblue (GNOME) and Fedora Kinoite (KDE).

%prep
%setup -q

%build
# Pure Python + GTK4/Libadwaita UI; no native compilation required.

%install
install -D -m 0755 usr/bin/sadeem-video-editor %{buildroot}%{_bindir}/sadeem-video-editor
install -D -m 0644 usr/share/applications/org.sadeem.VideoEditor.desktop %{buildroot}%{_datadir}/applications/org.sadeem.VideoEditor.desktop
install -D -m 0644 usr/share/icons/hicolor/scalable/apps/org.sadeem.VideoEditor.svg %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/org.sadeem.VideoEditor.svg
ln -sfn org.sadeem.VideoEditor.svg %{buildroot}%{_datadir}/icons/hicolor/scalable/apps/sadeem-video-editor.svg
install -d -m 0755 %{buildroot}%{_datadir}/sadeem-video-editor
install -m 0644 usr/share/sadeem-video-editor/*.py %{buildroot}%{_datadir}/sadeem-video-editor/

%files
%license LICENSE
%doc README.md
%attr(0755,root,root) %{_bindir}/sadeem-video-editor
%{_datadir}/applications/org.sadeem.VideoEditor.desktop
%{_datadir}/icons/hicolor/scalable/apps/org.sadeem.VideoEditor.svg
%{_datadir}/icons/hicolor/scalable/apps/sadeem-video-editor.svg
%{_datadir}/sadeem-video-editor/

%changelog
* Thu Dec 03 2026 Sadeem OS <saifdiv432@users.noreply.github.com> - 1.0.2-1
- Wave 4 fixes: daemon stderr drain, crop/blur bounds clamping, external audio output mapping/amix/atrim, VAAPI encoder guard, seek cooldown, overwrite reload, safe temp overlay paths, and headless test guard

* Sun Nov 29 2026 Sadeem OS <saifdiv432@users.noreply.github.com> - 1.0.0-1
- Initial standalone RPM release (v1.0.0) split from Sadeem OS
