from flask import Flask, render_template, request, send_file, flash, redirect, url_for
import yt_dlp
import requests
import os

app = Flask(__name__)
app.secret_key = 'super_secret_key' 
DOWNLOAD_FOLDER = 'downloads'

os.makedirs(DOWNLOAD_FOLDER, exist_ok=True)

PROXY_URL = None  # Set your proxy URL here if needed

def resolve_url(url):
    try:
        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
        proxies = {'http': PROXY_URL, 'https': PROXY_URL} if PROXY_URL else None
        response = requests.get(url, headers=headers, proxies=proxies, allow_redirects=True, timeout=5)
        return response.url
    except Exception:
        return url

@app.route('/', methods=['GET', 'POST'])
def index():
    ready_file = request.args.get('ready_file')

    if request.method == 'POST':
        raw_url = request.form.get('url')
        quality = request.form.get('quality')
        
        if not raw_url:
            flash("Please enter a valid video link.")
            return redirect('/')
        
        video_url = resolve_url(raw_url.strip())
        
        ydl_opts = {
            'outtmpl': os.path.join(DOWNLOAD_FOLDER, '%(title)s.%(ext)s'),
            'restrictfilenames': True,
            'noplaylist': True,
            'concurrent_fragment_downloads': 8
        }

        if PROXY_URL:
            ydl_opts['proxy'] = PROXY_URL

        is_tiktok = "tiktok.com" in video_url.lower()

        if quality == 'mp3':
            ydl_opts.update({
                'format': 'bestaudio/best',
                'postprocessors': [{
                    'key': 'FFmpegExtractAudio',
                    'preferredcodec': 'mp3',
                    'preferredquality': '192',
                }],
            })
        elif is_tiktok:
            ydl_opts.update({
                'format': 'bv*+ba/b',
                'merge_output_format': 'mp4'
            })
        elif quality == '1080':
            ydl_opts.update({
                'format': 'bestvideo[height<=1080]+bestaudio/best[height<=1080]',
                'merge_output_format': 'mp4'
            })
        elif quality == '1440':
            ydl_opts.update({
                'format': 'bestvideo[height<=1440]+bestaudio/best[height<=1440]',
                'merge_output_format': 'mp4'
            })
        elif quality == '2160':
            ydl_opts.update({
                'format': 'bestvideo[height<=2160]+bestaudio/best[height<=2160]',
                'merge_output_format': 'mp4'
            })
        else:
            ydl_opts.update({
                'format': 'bestvideo+bestaudio/best',
                'merge_output_format': 'mp4'
            })

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info_dict = ydl.extract_info(video_url, download=True)
                downloaded_file_path = ydl.prepare_filename(info_dict)
                
                if quality == 'mp3':
                    downloaded_file_path = os.path.splitext(downloaded_file_path)[0] + '.mp3'
                
                filename = os.path.basename(downloaded_file_path)
                return redirect(url_for('index', ready_file=filename))
                
        except Exception as e:
            flash(f"An error occurred: {str(e)}")
            return redirect('/')
            
    return render_template('index.html', ready_file=ready_file)

@app.route('/download_file/<filename>')
def download_file(filename):
    file_path = os.path.join(DOWNLOAD_FOLDER, filename)
    if os.path.exists(file_path):
        return send_file(file_path, as_attachment=True)
    flash("File not found.")
    return redirect('/')

if __name__ == "__main__":
    app.run(debug=True)