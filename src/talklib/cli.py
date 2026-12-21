import argparse
import os
import sys
import xml.etree.ElementTree as ET

def parse_args():
    parser = argparse.ArgumentParser(description="use talklib in the terminal")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--clean-audio", metavar="FILE",
                         help="overwrite a WAV in place or convert an MP3 to WAV and delete the MP3")
    cleanup = parser.add_argument_group("options for --clean-audio")
    cleanup.add_argument("--output", metavar="WAV",
                         help="override the WAV destination (overwrites). MP3 inputs are still deleted")
    cleanup.add_argument("--no-noise-reduction", action="store_true", help="skip hum and noise reduction")
    cleanup.add_argument("--keep-mouth-clicks", action="store_true", help="skip isolated mouth click edits")
    cleanup.add_argument("--no-normalize", action="store_true", help="skip loudness normalization")
    cleanup.add_argument("--intro-end", type=float, metavar="SECONDS",
                         help="protect the opening up to this time in the source (default: auto, 0 disables)")

    feed_template_help = "Generate an RSS feed template in the current directory"
    actions.add_argument('--feed-template', action='store_true', help=feed_template_help)

    new_podcast_directory_help = "Creates a new podcast directory on the server with the value you pass in. \
        You MUST have an RSS feed (feed.xml) and logo (image.jpg) in the current directory."
    actions.add_argument('--new-pod-dir', type=str, help=new_podcast_directory_help)

    download_feed_help:str = "Download the RSS feed from the folder on the server you specify."
    actions.add_argument('--download-feed', type=str, help=download_feed_help)

    upload_feed_help:str = "Upload the RSS feed to the folder on the server you specify."
    actions.add_argument('--upload-feed', type=str, help=upload_feed_help)

    args = parser.parse_args()
    if args.clean_audio is None and (args.output or args.no_noise_reduction or args.no_normalize
                                    or args.keep_mouth_clicks or args.intro_end is not None):
        parser.error("audio options require --clean-audio FILE")
    return args

def get_SSH():
    from talklib.pod import SSH, Notifications

    Notifications.prefix = "talklib CLI"
    notifications = Notifications()
    notifications.notify.email_enable = False
    ssh = SSH(notifications=notifications)
    return ssh

def download_feed(name: str):
    ssh = get_SSH()
    ssh.get_feed_from_folder(folder=name)

def upload_feed(name:str):
    if not os.path.isfile("feed.xml"):
        return print(f"cannot find 'feed.xml' in {os.getcwd()}. You must have this file in the current directory.")
    ssh = get_SSH()
    ssh.upload_feed_to_folder(folder=name)

def generate_feed_template():
    ET.register_namespace(prefix="atom", uri="http://www.w3.org/2005/Atom")
    ET.register_namespace(prefix="itunes", uri="http://www.itunes.com/dtds/podcast-1.0.dtd")
    feed = ET.fromstring(feed_template)
    tree = ET.ElementTree(feed)
    tree.write("feed.xml", encoding="utf-8", xml_declaration=True)
    # feed.write("feed.xml", encoding="utf-8", xml_declaration=True)
    print("'feed.xml' file created in " + os.getcwd())
    return

def new_podcast_dir(name: str):
    if not os.path.isfile("feed.xml"):
        return print(f"cannot find 'feed.xml' in {os.getcwd()}. You must have this file in the current directory.")

    if not os.path.isfile("image.jpg"):
        return print(f"cannot find 'image.jpg' in {os.getcwd()}. You must have this file in the current directory.")

    print("generating new podcast directory called " + name)

    ssh = get_SSH()
    ssh.make_new_folder(folder=name)
    ssh.upload_file(file="feed.xml", folder=name)
    ssh.upload_file(file="image.jpg", folder=name)

    print("done! you can now delete the local copies of the files")
    return

def _clean_with_progress(audio):
    """Keep live updates on stderr so scripts can capture the final report."""
    if not sys.stderr.isatty() or os.environ.get("TERM", "").lower() in ("dumb", "unknown"):
        print("Working on your file...", file=sys.stderr, flush=True)
        return audio.process()

    from rich.console import Console
    from rich.progress import BarColumn, Progress, SpinnerColumn, TextColumn, TimeElapsedColumn

    with Progress(
        SpinnerColumn("line"), TextColumn("{task.description}"), BarColumn(),
        TimeElapsedColumn(), console=Console(stderr=True), transient=True,
    ) as bar:
        task = bar.add_task("Working on your file...", total=8)

        def update(completed, message):
            bar.update(task, completed=completed, description=message, refresh=True)

        result = audio.process(progress=update)
        update(8, "Complete")
        return result


def main():
    if len(sys.argv) == 1: # if no arguments are passed
        return print("talklib -h for help")
    args = parse_args()

    if args.clean_audio is not None:
        from talklib.audio import TLAudio

        try:
            audio = TLAudio(
                args.clean_audio, output_file=args.output,
                noise_reduction=not args.no_noise_reduction,
                remove_mouth_clicks=not args.keep_mouth_clicks,
                normalization=not args.no_normalize,
                intro_end=args.intro_end,
            )
            result = _clean_with_progress(audio)
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"Audio cleanup failed: {exc}", file=sys.stderr)
            return 1
        print(result.summary())
        return 0

    if args.feed_template:
        return generate_feed_template()
    if args.new_pod_dir:
        return new_podcast_dir(name=args.new_pod_dir)
    if args.download_feed:
        return download_feed(name=args.download_feed)
    if args.upload_feed:
        return upload_feed(name=args.upload_feed)

feed_template: str = """
<rss xmlns:atom="http://www.w3.org/2005/Atom" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" version="2.0">
  <channel>
    <title>!!CHANGEME!!</title>
    <link>http://nashvilletalkinglibrary.org/</link>
    <atom:link href="https://assets.library.nashville.org/talkinglibrary/shows/!!CHANGEME!!/feed.xml" rel="self" type="application/rss+xml" />
    <description>
    !!CHANGEME!!
    </description>
    <copyright>© 1975-2022 Nashville Talking Library - Do not copy or redistribute</copyright>
    <docs>https://cyber.harvard.edu/rss/rss.html</docs>
    <generator>NTL Python Magic</generator>
    <webMaster>nashvilletalkinglibrary@gmail.com (Darth Vader)</webMaster>
    <itunes:owner>
      <itunes:name>Nashville Talking Library</itunes:name>
      <itunes:email>ntl@nashville.gov</itunes:email>
    </itunes:owner>
    <itunes:category text="Education" />
    <itunes:explicit>true</itunes:explicit>
    <itunes:image href="https://assets.library.nashville.org/talkinglibrary/shows/!!CHANGEME!!/image.jpg" />
    <image>
      <url>https://assets.library.nashville.org/talkinglibrary/shows/!!CHANGEME!!/image.jpg</url>
      <title>!!CHANGEME!!</title>
      <link>http://nashvilletalkinglibrary.org/</link>
    </image>
    <language>en</language>
    <lastBuildDate>leave me alone</lastBuildDate>
  </channel>
</rss>
"""

if __name__ == "__main__":
    sys.exit(main())
