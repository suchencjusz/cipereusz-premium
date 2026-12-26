# ffmpeg z debiana ciagnie 550 MB (sterowniki grafiki, kodeki wideo), a bot tylko odtwarza nim mowe
FROM python:3.12-slim AS ffmpeg
ARG FFMPEG_VERSION=9.1
ARG FFMPEG_SHA256=1a4d394ae63d190a526cd052eb4415c156b5c5e2df37efab41a7de0b8fde2433
RUN apt-get update && apt-get install -y --no-install-recommends curl gcc libc6-dev make xz-utils
WORKDIR /src
RUN curl -fsSLo ffmpeg.tar.xz "https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz" \
    && echo "${FFMPEG_SHA256}  ffmpeg.tar.xz" | sha256sum -c \
    && tar -xf ffmpeg.tar.xz --strip-components=1
# wejscie: wav (piper), mp3 (edge-tts) i ogg (nagrania do stt_bench), wyjscie: surowe pcm; filtry zostaja wszystkie
RUN ./configure --disable-autodetect --disable-x86asm --disable-doc --disable-debug --disable-network \
        --disable-ffplay --disable-ffprobe --disable-avdevice --disable-everything --enable-filters \
        --enable-protocol=file,pipe --enable-demuxer=wav,mp3,ogg --enable-parser=mpegaudio,opus,vorbis \
        --enable-decoder=pcm_s16le,pcm_s24le,pcm_s32le,pcm_f32le,mp3,mp3float,opus,vorbis \
        --enable-encoder=pcm_s16le --enable-muxer=pcm_s16le \
    && make -j"$(nproc)" ffmpeg \
    && strip ffmpeg

FROM python:3.12-slim AS deps
# tak samo jak przy uruchomieniu, inaczej .pyc nie pasuja i kazdy start kompiluje biblioteki od nowa
ENV PYTHONOPTIMIZE=1
# git tylko do pobrania py-cord
RUN apt-get update && apt-get install -y --no-install-recommends git
# zaleznosci osobno, zeby zmiana w kodzie nie instalowala ich od nowa
COPY requirements.txt ./
RUN python -m venv --without-pip /opt/venv \
    && pip --python /opt/venv/bin/python install --no-cache-dir -r requirements.txt

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONOPTIMIZE=1 \
    MALLOC_TRIM_THRESHOLD_=65536 \
    TZ=Europe/Warsaw \
    PATH=/opt/venv/bin:$PATH

WORKDIR /app

# libopus0: glos na discordzie, libfribidi0: pillow sklada nim tekst na memach
RUN apt-get update \
    && apt-get install -y --no-install-recommends libopus0 libfribidi0 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ffmpeg /src/ffmpeg /usr/local/bin/ffmpeg
COPY --from=deps /opt/venv /opt/venv
COPY cipereusz_premium ./cipereusz_premium

VOLUME ["/app/data"]

CMD ["python", "-m", "cipereusz_premium"]
