"""Built-in media source for Home Assistant's go2rtc.

``rtp`` packetises the camera's JPEG frames (RFC 2435) and PCMU audio,
``timeline`` keeps the timestamps monotonic, ``rtsp`` is the small loopback
only RTSP server that hands the result to go2rtc/ffmpeg.
"""
