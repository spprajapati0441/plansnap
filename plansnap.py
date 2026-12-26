import os
from flask.sessions import SessionInterface, SessionMixin
import io
import math
from flask import Flask, request, render_template_string, redirect, url_for, send_file, jsonify, session
import fitz  # PyMuPDF
import pandas as pd
import tempfile
import uuid
import json
from PIL import Image
import logging

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

app = Flask(__name__)

class MemorySession(dict, SessionMixin):
    sid = None

class MemorySessions(SessionInterface):
    store = {}
    def open_session(self, app, request):
        sid = request.cookies.get('plansnap_sid')
        if sid not in self.store:
            sid = uuid.uuid4().hex
            self.store[sid] = MemorySession()
            self.store[sid].sid = sid
        return self.store[sid]
    def save_session(self, app, session, response):
        response.set_cookie('plansnap_sid', session.sid, httponly=True, samesite='Lax')

app.session_interface = MemorySessions()
app.config['UPLOAD_FOLDER'] = '/tmp/uploads'

os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

app.config['SESSION_TYPE'] = 'filesystem'
app.config['SECRET_KEY'] = 'your_secret_key_here'

# Create upload folder if it doesn't exist
if not os.path.exists(app.config['UPLOAD_FOLDER']):
    os.makedirs(app.config['UPLOAD_FOLDER'])

# Home page: upload PDF
@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "POST":
        file = request.files.get("pdf_file")
        if file:
            # Generate a unique filename to avoid conflicts
            filename = f"{uuid.uuid4().hex}_{file.filename}"
            filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
            file.save(filepath)
            
            # Store file path in session
            session['current_pdf_path'] = filepath
            session['current_page_num'] = 0
            session['annotations'] = {}
            session['scale'] = None
            session['data_for_excel'] = []
            session['original_scale'] = None
            session['zoom_level'] = 1.5
            session['undo_stack'] = {}

            return redirect(url_for("view_page", page_num=0))
    return render_template_string(HOME_TEMPLATE)

# View a specific PDF page with annotation controls
@app.route("/page/<int:page_num>")
def view_page(page_num):
    if 'current_pdf_path' not in session:
        return redirect(url_for('index'))
    
    try:
        pdf_doc = fitz.open(session['current_pdf_path'])
        total_pages = len(pdf_doc)
        
        if page_num >= total_pages:
            page_num = total_pages - 1
        if page_num < 0:
            page_num = 0
            
        session['current_page_num'] = page_num
        
        return render_template_string(
            VIEW_PAGE_TEMPLATE,
            page_num=page_num,
            total_pages=total_pages,
            has_scale=session.get('scale') is not None,
            annotations=session.get('annotations', {}).get(str(page_num), []),
            zoom_level=session.get('zoom_level', 1.5)
        )
    except Exception as e:
        return f"Error loading PDF: {str(e)}", 500

# Draw one PDF page as a PNG image (uses PyMuPDF, so Poppler is not needed)
def render_page(page_num):
    if 'current_pdf_path' not in session:
        return None, "No PDF loaded"
    try:
        zoom = session.get('zoom_level', 1.5)
        with fitz.open(session['current_pdf_path']) as doc:
            pix = doc[page_num].get_pixmap(matrix=fitz.Matrix(zoom, zoom))
            return io.BytesIO(pix.tobytes("png")), None
    except Exception as e:
        return None, f"Error converting page: {str(e)}"

# Endpoint to return PDF page as image
@app.route("/get_page_image/<int:page_num>")
def get_page_image(page_num):
    buf, error = render_page(page_num)
    if error:
        return error, 500
    return app.response_class(buf.getvalue(), mimetype="image/png")

# Updated Adjust Zoom API
@app.route("/api/adjust_zoom", methods=["POST"])
def adjust_zoom():
    data = request.json
    zoom_action = data.get('action')
    
    current_zoom = session.get('zoom_level', 1.5)
    current_scale = session.get('scale')
    original_scale = session.get('original_scale')
    
    if zoom_action == 'in':
        new_zoom = min(current_zoom * 1.2, 3.0)  # Max zoom of 3x
    elif zoom_action == 'out':
        new_zoom = max(current_zoom / 1.2, 0.2)  # Min zoom of 0.2x
    else:
        return jsonify({"success": False, "error": "Invalid zoom action"}), 400
    
    # Keep the scale correct: it is "real length per screen pixel"
    if current_scale is not None:
        session['scale'] = current_scale * current_zoom / new_zoom

    session['zoom_level'] = new_zoom
    
    return jsonify({
        "success": True, 
        "zoom_level": new_zoom,
        "scale": session.get('scale'),
        "message": f"Zoom set to {new_zoom:.2f}"
    })


# API to set scale
@app.route("/api/set_scale", methods=["POST"])
def set_scale():
    data = request.json
    points = data.get('points', [])
    known_distance = data.get('known_distance')
    
    if len(points) != 2 or not known_distance:
        return jsonify({"success": False, "error": "Invalid data"}), 400
    
    # Calculate pixel distance
    point1, point2 = points
    pixel_distance = math.sqrt((point2[0] - point1[0])**2 + (point2[1] - point1[1])**2)
    
    # Calculate scale (real-world units per pixel)
    scale = known_distance / pixel_distance
    session['scale'] = scale
    
    # Store scale reference as special annotation
    page_num = str(session['current_page_num'])
    annotations = session.get('annotations', {})
    
    if page_num not in annotations:
        annotations[page_num] = []
    
    # Check if there's already a scale reference and replace it
    for i, anno in enumerate(annotations.get(page_num, [])):
        if anno.get('type') == 'scale_reference':
            annotations[page_num].pop(i)
            break
    
    annotations[page_num].append({
        'type': 'scale_reference',
        'points': [[c / session.get('zoom_level', 1.5) for c in p] for p in points],
        'label': f"Scale line: {float(known_distance):.3f} m"
    })
    
    session['annotations'] = annotations
    
    return jsonify({
        "success": True, 
        "scale": scale,
        "message": f"Scale set: this line = {float(known_distance):.3f} m"
    })

# API to reset scale
@app.route("/api/reset_scale", methods=["POST"])
def reset_scale():
    session['scale'] = None
    
    # Old measurements depend on the old scale, so remove them all
    session['annotations'] = {}
    session['undo_stack'] = {}
    session['data_for_excel'] = []

    return jsonify({"success": True, "message": "Scale has been reset"})

@app.route("/api/create_annotation", methods=["POST"])
def create_annotation():
    data = request.json
    annotation_type = data.get('type')
    points = data.get('points', [])
    label = data.get('label', '')

    is_poly = len(points) == 4 and data.get("rect_type") in ("floor", "ceiling")
    if not (len(points) == 2 or is_poly) or not annotation_type:
        return jsonify({"success": False, "error": "Invalid data"}), 400

    page_num = str(session.get('current_page_num', data.get("page_num")))

    if "annotations" not in session:
        session["annotations"] = {}

    if page_num not in session["annotations"]:
        session["annotations"][page_num] = []

    # Track undo stack
    if page_num not in session["undo_stack"]:
        session["undo_stack"][page_num] = []

    # Get the image size
    img_byte_arr, error = render_page(int(page_num))
    if error:
        return jsonify({"success": False, "error": error}), 400

    img = Image.open(img_byte_arr)
    img_width, img_height = img.size  # Get actual image dimensions

    # Get the PDF page size
    pdf_path = session.get("current_pdf_path", "")
    if not pdf_path:
        return jsonify({"success": False, "error": "PDF not loaded"}), 400

    with fitz.open(pdf_path) as doc:
        pdf_page = doc[int(page_num)]
        pdf_width = pdf_page.rect.width  # Actual PDF width
        pdf_height = pdf_page.rect.height  # Actual PDF height

    # Calculate scaling factors
    scale_x = pdf_width / img_width
    scale_y = pdf_height / img_height

    # Scale the annotation points
    scaled_points = [[p[0] * scale_x, p[1] * scale_y] for p in points]

    # Categorize activity type
    rect_type = data.get("rect_type", "").lower()
    line_activities = ['wall', 'door', 'window', 'panel']
    area_activities = ['floor', 'ceiling', 'pillar']
    
    is_line_activity = rect_type in line_activities
    is_area_activity = rect_type in area_activities

    # Calculate dimensions
    if is_poly:
        # put the corners in order around the centre, so lines never cross
        cx = sum(p[0] for p in points) / 4
        cy = sum(p[1] for p in points) / 4
        order = sorted(range(4), key=lambda i: math.atan2(points[i][1] - cy, points[i][0] - cx))
        points = [points[i] for i in order]
        scaled_points = [scaled_points[i] for i in order]
        # shoelace formula for the area of any shape
        pixel_area = abs(sum(points[i][0] * points[i - 1][1] - points[i - 1][0] * points[i][1]
                             for i in range(4))) / 2
        poly_area = pixel_area * session.get("scale", 1) ** 2
    p1, p2 = points[0], points[1]
    width = abs(p2[0] - p1[0]) * session.get("scale", 1)
    height = abs(p2[1] - p1[1]) * session.get("scale", 1)
   
    # For line activities, calculate total length
    if is_line_activity:
        length = math.sqrt((p2[0] - p1[0])**2 + (p2[1] - p1[1])**2) * session.get("scale", 1)
        width = length  # Set width to total length
        height = 0  # No height for line activities
        plan_height=0
        unit = "m"
        height = float(data.get("comp_thick") or 0)        # thickness
        plan_height = float(data.get("comp_height") or 0)  # component height
    else:
        key = "comp_height" if rect_type == "pillar" else "comp_thick"
        plan_height = float(data.get(key) or 0)
        unit = "sq m"

    # Add to Excel data
    excel_data = session.get("data_for_excel", [])
    excel_data.append([
        data.get("rect_name", f"Item {len(excel_data) + 1}"),
        data.get("parent_area", ""),
        round(width,3),
        round(height,3),
        plan_height,
        data.get("replicas", 1),
        unit,
        data.get("rect_type", "Unknown")
    ])
    if is_poly:
        area = poly_area
        excel_data[-1][2:4] = ["", ""]
    elif is_line_activity:
        area = width * plan_height
    else:
        area = width * height
    excel_data[-1].append(round(area, 3))

    if is_line_activity:
        label = f"{label}: {width:.2f} m"
        label += f" | H {plan_height:g} m | T {height:g} m"
    else:
        label = f"{label}: {width:.2f} m x {height:.2f} m = {width * height:.2f} sq m"

    if is_poly:
        label = f"{data.get('rect_name')} ({rect_type}): {poly_area:.2f} sq m"
        annotation_type = "polygon"

    # Store annotation
    annotation = {
        "type": "line" if is_line_activity else annotation_type,
        "points": scaled_points,
        "label": label,
        "dimensions": [width, height],
        "row": excel_data[-1],
        "id": uuid.uuid4().hex,
        "cut_from": data.get("cut_from") if rect_type in ("door", "window") else None
    }

    session["annotations"][page_num].append(annotation)
    session["undo_stack"][page_num].append(annotation)

    return jsonify({"success": True, "message": f"Added {annotation_type} annotation"})
def excel_rows():
    pages = session.get('annotations', {})
    items = [a for p in sorted(pages, key=int) for a in pages[p] if 'row' in a]
    walls = {a['id']: a['row'][0] for a in items if a['row'][7] == 'wall'}
    cut = {}  # total opening area to subtract from each wall
    for a in items:
        if a.get('cut_from') in walls:
            cut[a['cut_from']] = cut.get(a['cut_from'], 0) + a['row'][8] * a['row'][5]
    rows = []
    for a in items:
        r = a['row']
        opening = r[7] in ('door', 'window')
        net = "" if opening else round(max(r[8] * r[5] - cut.get(a['id'], 0), 0), 3)
        rows.append(r + [net, walls.get(a.get('cut_from'), "")])
    return rows

# API to undo last annotation
@app.route("/api/undo_annotation", methods=["POST"])
def undo_annotation():
    items = session.get('annotations', {}).get(str(session.get('current_page_num')), [])
    for i in range(len(items) - 1, -1, -1):
        if 'row' in items[i]:  # never remove the scale line
            del items[i]
            return jsonify({"success": True, "message": "Last measurement removed"})
    return jsonify({"success": False, "message": "Nothing to undo"})

# API to clear annotations
@app.route("/api/clear_annotations", methods=["POST"])
def clear_annotations():
    page_num = str(session['current_page_num'])
    annotations = session.get('annotations', {})
    
    if page_num in annotations:
        # Keep scale reference, remove others
        scale_refs = [a for a in annotations[page_num] if a.get('type') == 'scale_reference']
        annotations[page_num] = scale_refs
        session['annotations'] = annotations
        
        return jsonify({
            "success": True, 
            "message": f"Annotations cleared from page {int(page_num) + 1}"
        })
    
    return jsonify({"success": True, "message": "No annotations to clear"})

# Export annotations to PDF
def adjust_coordinates(x, y, width, height, page_rotation, page_width, page_height):
    if page_rotation == 90:
        return y, page_width - x, width, height
    elif page_rotation == 180:
        return page_width - x, page_height - y, width, height
    elif page_rotation == 270:
        return page_height - y, x, width, height
    return x, y, width, height

@app.route("/api/save_pdf", methods=["POST"])
def save_pdf():
    logging.info("Received request to save PDF annotations")
    if 'current_pdf_path' not in session:
        logging.warning("No PDF loaded in session")
        return jsonify({"success": False, "error": "No PDF loaded"}), 400
    
    try:
        doc = fitz.open(session['current_pdf_path'])
        annotations = session.get('annotations', {})
        
        for page_num_str, page_annotations in annotations.items():
            page_num = int(page_num_str)
            page = doc[page_num]
            page_rotation = page.rotation
            page_width, page_height = page.rect.width, page.rect.height
            
            filtered_annotations = [
                anno for anno in page_annotations 
                if anno.get('type') != 'scale_reference'
            ]
            
            for anno in filtered_annotations:
                points = anno.get('points', [])
                if anno.get('type') == 'polygon':
                    for i in range(len(points)):
                        page.draw_line(points[i - 1], points[i], color=(0, 0, 1), width=2)
                    page.insert_text(points[0], anno.get('label', ''), fontsize=8, color=(0, 0, 1))
                    continue
                if len(points) != 2:
                    logging.warning(f"Skipping annotation with invalid points: {anno}")
                    continue
                
                if anno.get('type') == 'line':
                    start, end = points
                    start = adjust_coordinates(start[0], start[1], 0, 0, page_rotation, page_width, page_height)[:2]
                    end = adjust_coordinates(end[0], end[1], 0, 0, page_rotation, page_width, page_height)[:2]
                    page.draw_line(start, end, color=(1, 0, 0), width=2)
                    page.insert_text((start[0], start[1] - 10), 
                                   anno.get('label', ''), color=(0, 0, 1))
                    logging.info(f"Drew line annotation: {anno}")
                
                elif anno.get('type') == 'square':
                    p1, p2 = points
                    x1, y1, _, _ = adjust_coordinates(p1[0], p1[1], 0, 0, page_rotation, page_width, page_height)
                    x2, y2, _, _ = adjust_coordinates(p2[0], p2[1], 0, 0, page_rotation, page_width, page_height)
                    
                    page.draw_line((x1, y1), (x2, y1), color=(0, 1, 0), width=2)
                    page.draw_line((x2, y1), (x2, y2), color=(0, 1, 0), width=2)
                    page.draw_line((x2, y2), (x1, y2), color=(0, 1, 0), width=2)
                    page.draw_line((x1, y2), (x1, y1), color=(0, 1, 0), width=2)
                    page.insert_text((x1, y1 - 10), anno.get('label', ''), color=(0, 0, 1))
                    logging.info(f"Drew square annotation: {anno}")
        
        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix='.pdf')
        doc.save(temp_file.name)
        temp_file.close()
        
        temp_filename = os.path.basename(temp_file.name)
        session['temp_pdf'] = temp_file.name
        
        logging.info(f"Saved annotated PDF as {temp_filename}")
        
        return jsonify({
            "success": True, 
            "filename": temp_filename,
            "download_url": url_for('download_pdf', filename=temp_filename)
        })
    
    except Exception as e:
        logging.error(f"Error while saving PDF: {str(e)}")
        return jsonify({"success": False, "error": str(e)}), 500
# Download the saved PDF
@app.route("/download/pdf/<filename>")
def download_pdf(filename):
    if 'temp_pdf' not in session:
        return "No PDF available", 404
    
    return send_file(
        session['temp_pdf'],
        as_attachment=True,
        download_name="annotated_pdf.pdf",
        mimetype="application/pdf"
    )

# Export data to Excel
@app.route("/api/save_excel", methods=["POST"])
def save_excel():
    excel_data = excel_rows()
    
    if not excel_data:
        return jsonify({"success": False, "error": "No data to export"}), 400
    
    try:
        # Create DataFrame
        df = pd.DataFrame(excel_data, columns=['Name', 'Parent Area', 'Length (m)', 'Width / Thickness (m)', 'Height / Thickness (m)', 'Quantity', 'Unit', 'Type', 'Area (sq m, each)', 'Net Area (sq m, total)', 'Cut From Wall'])
        
        # Save to temporary file
        temp_file = tempfile.NamedTemporaryFile(delete=False, suffix='.xlsx')
        df.to_excel(temp_file.name, index=False)
        temp_file.close()
        
        # Return temporary file path to client for download
        temp_filename = os.path.basename(temp_file.name)
        session['temp_excel'] = temp_file.name
        
        return jsonify({
            "success": True, 
            "filename": temp_filename,
            "download_url": url_for('download_excel', filename=temp_filename)
        })
    
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500
    
# Add a new route to get data preview
@app.route("/api/get_data_preview", methods=["GET"])
def get_data_preview():
    excel_data = excel_rows()
    
    if not excel_data:
        return jsonify({"success": False, "message": "No data available"})
    
    return jsonify({
        "success": True, 
        "data": excel_data
    })

# Download the saved Excel file
@app.route("/download/excel/<filename>")
def download_excel(filename):
    if 'temp_excel' not in session:
        return "No Excel file available", 404
    
    return send_file(
        session['temp_excel'],
        as_attachment=True,
        download_name="annotated_data.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

# HTML Templates
HOME_TEMPLATE = """
<!doctype html>
<html>
<head>
  <title>PDF Measurement and Annotation Tool</title>
  <style>
    body { font-family: Arial, sans-serif; margin: 20px; background-color: #f5f5f5; }
    .upload-container { 
      width: 500px; margin: 50px auto; padding: 30px; 
      border: 1px solid #ccc; background-color: white;
      box-shadow: 0 2px 5px rgba(0,0,0,0.1);
      border-radius: 8px;
    }
    h1 { text-align: center; color: #333; }
    .form-group { margin-bottom: 20px; }
    label { display: block; margin-bottom: 5px; font-weight: bold; }
    input[type="file"] { width: 100%; padding: 10px; border: 1px solid #ddd; border-radius: 4px; }
    button { 
      background-color: #4CAF50; color: white; padding: 12px 20px; 
      border: none; cursor: pointer; width: 100%; font-size: 16px;
      border-radius: 4px;
    }
    button:hover { background-color: #45a049; }
    body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
           background:linear-gradient(135deg,#0f172a,#1e3a5f); font-family:-apple-system,Segoe UI,Arial,sans-serif; }
    .upload-container { width:min(480px,88vw); margin:0; padding:40px; border:0; border-radius:16px; box-shadow:0 20px 50px rgba(0,0,0,.35); }
    h1 { margin:0 0 6px; color:#0f172a; }
    .sub { text-align:center; color:#64748b; margin:0 0 24px; }
    ol { color:#475569; line-height:1.8; padding-left:20px; }
    input[type="file"] { box-sizing:border-box; border:2px dashed #94a3b8; border-radius:10px; padding:22px; }
    button, button:hover { background:#2563eb; border-radius:10px; font-weight:600; }
  </style>
</head>
<body>
  <div class="upload-container">
    <h1>PlanSnap</h1>
    <p class="sub">Measure quantities from PDF drawings, in metres</p>
    <form method="post" enctype="multipart/form-data">
      <div class="form-group">
        <label for="pdf_file">Select a PDF file:</label>
        <input type="file" name="pdf_file" id="pdf_file" accept="application/pdf" required>
      </div>
      <button type="submit">Upload and Open</button>
    </form>
    <ol><li>Upload your drawing</li><li>Set the scale using a known dimension</li><li>Measure, preview and export to Excel</li></ol>
  </div>
</body>
</html>
"""

VIEW_PAGE_TEMPLATE = """
<!doctype html>
<html>
<head>
  <title>PDF Measurement Annotation - Page {{ page_num+1 }}</title>
  <style>
    body { font-family: Arial, sans-serif; margin: 0; padding: 0; }
    .container { display: flex; flex-direction: column; height: 100vh; }
    #toolbar {
      background-color: #f0f0f0; padding: 10px; display: flex;
      justify-content: space-between; border-bottom: 1px solid #ccc;
    }
    .button-group { display: flex; gap: 10px; }
    .btn {
      padding: 8px 15px; border: none; border-radius: 4px; cursor: pointer;
      font-size: 14px; font-weight: bold;
    }
    .btn-primary { background-color: #4CAF50; color: white; }
    .btn-secondary { background-color: #f1f1f1; color: #333; border: 1px solid #ccc; }
    .btn-danger { background-color: #f44336; color: white; }
    .btn-warning { background-color: #ff9800; color: white; }
    
    #canvas-container {
      flex-grow: 1; overflow: auto; position: relative;
      background-color: #e0e0e0;
    }
    #pdfCanvas { display: block; margin: 20px auto; background-color: white; }
    #status-bar {
      background-color: #333; color: white; padding: 5px 10px;
      font-size: 14px;
    }
    .modal {
      display: none; position: fixed; z-index: 100; left: 0; top: 0;
      width: 100%; height: 100%; background-color: rgba(0,0,0,0.4);
    }
    .modal-content {
      background-color: white; margin: 15% auto; padding: 20px;
      border: 1px solid #888; width: 50%; border-radius: 5px;
    }
    .input-group { margin-bottom: 15px; }
    .input-group label { display: block; margin-bottom: 5px; }
    .input-group input { width: 100%; padding: 8px; }
    .modal-buttons { display: flex; justify-content: flex-end; gap: 10px; }
     #data-preview-modal {
      display: none;
      position: fixed;
      z-index: 100;
      left: 0;
      top: 0;
      width: 100%;
      height: 100%;
      background-color: rgba(0,0,0,0.4);
    }
    #data-preview-content {
      background-color: white;
      margin: 10% auto;
      padding: 20px;
      border: 1px solid #888;
      width: 80%;
      max-height: 70%;
      overflow-y: auto;
    }
    #data-table {
      width: 100%;
      border-collapse: collapse;
    }
    #data-table th, #data-table td {
      border: 1px solid #ddd;
      padding: 8px;
      text-align: left;
    }
    #data-table th {
      background-color: #f2f2f2;
    }
    body { font-family:-apple-system,Segoe UI,Arial,sans-serif; }
    #toolbar { background:#0f172a; border:0; padding:12px; flex-wrap:wrap; gap:8px; color:#e2e8f0; align-items:center; }
    .button-group { flex-wrap:wrap; gap:8px; align-items:center; }
    .btn { border-radius:8px; padding:9px 14px; text-decoration:none; }
    .btn:hover:not(:disabled) { filter:brightness(1.12); }
    .btn:disabled { opacity:.4; cursor:not-allowed; }
    .btn-primary { background:#2563eb; }
    .btn-secondary { background:#e2e8f0; border:0; color:#0f172a; }
    .btn-warning { background:#f59e0b; }
    .btn-danger { background:#dc2626; }
    #status-bar { background:#0f172a; padding:8px 14px; }
    .modal-content, #data-preview-content { border:0; border-radius:14px; box-shadow:0 20px 50px rgba(0,0,0,.3); }
    .modal-content { margin:5vh auto; max-width:520px; max-height:85vh; overflow-y:auto; }
    .modal-content input, .modal-content select { box-sizing:border-box; border:1px solid #cbd5e1; border-radius:8px; }
    #data-table th { background:#0f172a; color:#fff; }
    #data-table tr:nth-child(even) td { background:#f8fafc; }
  </style>
</head>
<body>
  <div class="container">
    <div id="toolbar">
      <div class="button-group">
        <a href="{{ url_for('index') }}" class="btn btn-secondary">← Back to Home</a>
        <span>Page {{ page_num+1 }} of {{ total_pages }}</span>
        <button id="prev-btn" class="btn btn-secondary" {% if page_num == 0 %}disabled{% endif %}>
          Previous Page
        </button>
        <button id="next-btn" class="btn btn-secondary" {% if page_num == total_pages - 1 %}disabled{% endif %}>
          Next Page
        </button>
      </div>
      <div class="button-group">
        <button id="zoom-in-btn" class="btn btn-secondary">Zoom In</button>
        <button id="zoom-out-btn" class="btn btn-secondary">Zoom Out</button>
        <button id="undo-btn" class="btn btn-secondary">Undo Last</button>
        <button id="set-scale-btn" class="btn btn-primary">Set Scale</button>
        <button id="reset-scale-btn" class="btn btn-warning" {% if not has_scale %}disabled{% endif %}>Reset Scale</button>
        <button id="measure-btn" class="btn btn-primary" {% if not has_scale %}disabled{% endif %}>Add Measurement</button>
        <button id="clear-btn" class="btn btn-danger">Clear Annotations</button>
      </div>
      <div class="button-group">
        <button id="preview-data-btn" class="btn btn-secondary">Preview Data</button>
        <button id="save-pdf-btn" class="btn btn-primary">Save PDF</button>
        <button id="save-excel-btn" class="btn btn-primary">Save Data to Excel</button>
      </div>
    </div>
    
    <div id="canvas-container">
      <canvas id="pdfCanvas"></canvas>
    </div>
    
    <div id="status-bar">Ready. First click two points to set scale.</div>
  </div>
  
  <!-- Scale Setting Modal -->
  <div id="scale-modal" class="modal">
    <div class="modal-content">
      <h3>Set Scale</h3>
      <div class="input-group">
        <label for="known-distance">Enter the real-world distance between the two points:</label>
        <input type="text" id="known-distance" placeholder="8'  or  3'-5&quot;  or metres like 2.4">
      </div>
      <div class="modal-buttons">
        <button id="cancel-scale-btn" class="btn btn-secondary">Cancel</button>
        <button id="confirm-scale-btn" class="btn btn-primary">Set Scale</button>
      </div>
    </div>
  </div>

  <!-- [Previous HTML remains the same] -->
    
    <!-- Data Preview Modal -->
    <div id="data-preview-modal">
      <div id="data-preview-content">
        <h3>Current Measurement Data</h3>
        <table id="data-table">
          <thead>
            <tr>
              <th>Name</th>
              <th>Parent Area</th>
              <th>Length (m)</th>
              <th>Width / Thickness (m)</th>
              <th>Height / Thickness (m)</th>
              <th>Quantity</th>
              <th>Unit</th>
              <th>Type</th>
              <th>Area (sq m, each)</th>
              <th>Net Area (sq m, total)</th>
              <th>Cut From Wall</th>
            </tr>
          </thead>
          <tbody id="data-table-body">
            <!-- Data rows will be dynamically populated -->
          </tbody>
        </table>
        <div id="totals" style="margin-top:14px;font-weight:600;line-height:1.7;white-space:pre-line;"></div>
        <div style="margin-top: 15px; text-align: right;">
          <button id="close-preview-btn" class="btn btn-secondary">Close</button>
        </div>
      </div>
    </div>

  <!-- Measurement Modal -->
  <div id="measure-modal" class="modal">
    <div class="modal-content">
      <h3>Add Measurement</h3>
      <div class="input-group">
        <label for="rect-type">Type:</label>
        <select id="rect-type" style="width:100%;padding:8px;" onchange="changeType(this.value)"><option value="wall">wall</option><option value="door">door</option><option value="window">window</option><option value="panel">panel</option><option value="floor">floor</option><option value="ceiling">ceiling</option><option value="pillar">pillar</option></select>
      </div>
      <div class="input-group">
        <label for="rect-name">Name:</label>
        <input type="text" id="rect-name" placeholder="Name">
      </div>
      <div class="input-group">
        <label for="parent-area">Parent Area (room or zone):</label>
        <input type="text" id="parent-area" placeholder="e.g. Bedroom 1" style="width:100%;padding:8px;">
      </div>
      <div class="input-group" id="cut-box" style="display:none;">
        <label for="cut-from">Subtract from which wall?</label>
        <select id="cut-from" style="width:100%;padding:8px;"></select>
      </div>
      <div class="input-group" id="h-box">
        <label for="comp-height" id="h-label">Height (m):</label>
        <input type="number" id="comp-height" value="3" min="0" step="any" style="width:100%;padding:8px;">
      </div>
      <div class="input-group" id="t-box">
        <label for="comp-thick" id="t-label">Thickness (m):</label>
        <input type="number" id="comp-thick" value="0.23" min="0" step="any" style="width:100%;padding:8px;">
      </div>
      <div class="input-group">
        <label for="comp-qty">Quantity (number of same items):</label>
        <input type="number" id="comp-qty" value="1" min="1" step="1" style="width:100%;padding:8px;">
      </div>
      <script>
        // [height label, default, thickness label, default]; null hides a box
        const DEFAULTS = {
          wall:    ['Wall height (m):', 3, 'Wall thickness (m):', 0.23],
          door:    ['Door height (m):', 2.1, 'Shutter thickness (m):', 0.035],
          window:  ['Window height (m):', 1.2, 'Frame thickness (m):', 0.1],
          panel:   ['Panel height (m):', 2.4, 'Panel thickness (m):', 0.018],
          floor:   [null, 0, 'Floor finish thickness (m):', 0.05],
          ceiling: [null, 0, 'Ceiling board thickness (m):', 0.0125],
          pillar:  ['Pillar height (m):', 3, null, 0]
        };
        function showFields(type) {
          const opening = type === 'door' || type === 'window';
          document.getElementById('cut-box').style.display = opening ? 'block' : 'none';
          const list = document.getElementById('cut-from');
          list.length = 0;
          list.add(new Option('Do not subtract', ''));
          annotations.filter(a => a.row && a.row[7] === 'wall').forEach(a => {
            const room = a.row[1] ? ', ' + a.row[1] : '';
            list.add(new Option(a.row[0] + ' (' + a.row[2] + ' m' + room + ')', a.id));
          });
          list.selectedIndex = list.length - 1;  // latest wall
          const d = DEFAULTS[type];
          [['h', 'comp-height', 0], ['t', 'comp-thick', 2]].forEach(([k, id, i]) => {
            document.getElementById(k + '-box').style.display = d[i] ? 'block' : 'none';
            if (d[i]) document.getElementById(k + '-label').textContent = d[i];
            document.getElementById(id).value = d[i + 1];
          });
        }
      </script>
      <!-- New section to display measurements -->
      <div id="measurements-preview" class="input-group">
        <label>Measurements:</label>
        <p id="pixel-length-display"></p>
        <p id="original-length-display"></p>
      </div>
      <div class="modal-buttons">
        <button id="cancel-measure-btn" class="btn btn-secondary">Cancel</button>
        <button id="confirm-measure-btn" class="btn btn-primary">Add</button>
      </div>
    </div>
  </div>

  <script>
     // Global variables
    const canvas = document.getElementById('pdfCanvas');
    const ctx = canvas.getContext('2d');
    let points = [];
    let currentAction = null;
    let imageObj = null;
    let annotations = {{ annotations|tojson|safe }};
    // Preview Data Button Handler
    document.getElementById('preview-data-btn').addEventListener('click', async () => {
      try {
        const response = await fetch('/api/get_data_preview', {
          method: 'GET',
          headers: {'Content-Type': 'application/json'}
        });
        const result = await response.json();
        
        if (result.success) {
          const tableBody = document.getElementById('data-table-body');
          tableBody.innerHTML = ''; // Clear previous data
          
          result.data.forEach(row => {
            const tr = document.createElement('tr');
            row.forEach(cell => {
              const td = document.createElement('td');
              td.textContent = cell;
              tr.appendChild(td);
            });
            tableBody.appendChild(tr);
          });
          
          const totals = {};
          result.data.forEach(r => {
            const key = (r[1] || 'No room') + ' · ' + r[7];
            totals[key] = totals[key] || { len: 0, area: 0 };
            if (r[6] === 'm') totals[key].len += r[2] * r[5];
            const opening = r[7] === 'door' || r[7] === 'window';
            totals[key].area += opening ? r[8] * r[5] : Number(r[9]) || 0;
          });
          document.getElementById('totals').textContent = 'Totals by room and type (walls are net of doors and windows)\\n' +
            Object.entries(totals).map(([k, t]) =>
              k + ': ' + (t.len ? t.len.toFixed(2) + ' m, ' : '') + t.area.toFixed(2) + ' sq m').join('\\n');
          document.getElementById('data-preview-modal').style.display = 'block';
        } else {
          updateStatus('No data available');
        }
      } catch (error) {
        console.error('Error previewing data:', error);
        updateStatus('Error retrieving data');
      }
    });

    // Close Preview Modal
    document.getElementById('close-preview-btn').addEventListener('click', () => {
      document.getElementById('data-preview-modal').style.display = 'none';
    });

    // Updated Zoom controls
    document.getElementById('zoom-in-btn').addEventListener('click', async () => {
       try {
        const response = await fetch('/api/adjust_zoom', {
         method: 'POST',
         headers: {'Content-Type': 'application/json'},
         body: JSON.stringify({ action: 'in' })
        });
        const result = await response.json();
        if (result.success) {
          updateStatus(`Zoomed in. Current zoom: ${result.zoom_level.toFixed(2)}`);
          // Reload the page image with new zoom
          location.reload();
        }
      } catch (error) {
        console.error('Zoom in error:', error);
        updateStatus('Error zooming in');
      }
    });

    document.getElementById('zoom-out-btn').addEventListener('click', async () => {
       try {
        const response = await fetch('/api/adjust_zoom', {
         method: 'POST',
         headers: {'Content-Type': 'application/json'},
         body: JSON.stringify({ action: 'out' })
        });
        const result = await response.json();
        if (result.success) {
          updateStatus(`Zoomed out. Current zoom: ${result.zoom_level.toFixed(2)}`);
          // Reload the page image with new zoom
          location.reload();
        }
      } catch (error) {
        console.error('Zoom out error:', error);
        updateStatus('Error zooming out');
      }
    });
      // Adjust zoom handler to preserve state
    async function adjustZoom(action) {
      try {
        const response = await fetch('/api/adjust_zoom', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({ action: action })
        });
        const result = await response.json();
        if (result.success) {
          // Preserve important session variables
          const currentScale = result.scale;
          const currentZoom = result.zoom_level;
          
          updateStatus(`Zoomed ${action}. Current zoom: ${currentZoom.toFixed(2)}`);
          
          // Reload the page, ensuring state is preserved
          window.location.reload();
        }
      } catch (error) {
        console.error(`Zoom ${action} error:`, error);
        updateStatus(`Error zooming ${action}`);
      }
    }

    // Update zoom button event listeners

     // Undo button handler
     document.getElementById('undo-btn').addEventListener('click', async () => {
       try {
         const response = await fetch('/api/undo_annotation', {
         method: 'POST',
         headers: {'Content-Type': 'application/json'}
        });
         const result = await response.json();
         if (result.success) {
          updateStatus(result.message);
          location.reload();
        } else {
          updateStatus(result.message);
        }
      } catch (error) {
        console.error('Undo error:', error);
        updateStatus('Error undoing last annotation');
      }
    });

    // Navigation buttons
    document.getElementById('prev-btn').addEventListener('click', () => {
      window.location.href = "{{ url_for('view_page', page_num=page_num-1) }}";
    });
    
    document.getElementById('next-btn').addEventListener('click', () => {
      window.location.href = "{{ url_for('view_page', page_num=page_num+1) }}";
    });
    
    // Button handlers
    document.getElementById('set-scale-btn').addEventListener('click', () => {
      currentAction = 'setScale';
      points = [];
      updateStatus('Click two points on the image to set the scale.');
    });
    
    document.getElementById('reset-scale-btn').addEventListener('click', async () => {
      if (confirm('Are you sure you want to reset the scale? This will also delete ALL measurements on every page.')) {
        try {
          const response = await fetch('/api/reset_scale', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'}
          });
          const result = await response.json();
          if (result.success) {
            updateStatus(result.message);
            document.getElementById('reset-scale-btn').disabled = true;
            document.getElementById('measure-btn').disabled = true;
                        // Remove scale reference from display
            annotations = [];
            redrawCanvas();
          }
        } catch (error) {
          console.error('Error resetting scale:', error);
        }
      }
    });
    
    document.getElementById('parent-area').value = localStorage.getItem('parentArea') || '';
    let pendingType = 'wall';
    const isAreaType = t => t === 'floor' || t === 'ceiling';
    function changeType(type) {
      pendingType = type;
      showFields(type);
      if (isAreaType(type) && points.length === 2) {
        hideModal('measure-modal');
        currentAction = 'area';   // keep the 2 corners, collect 2 more
        updateStatus('Now click the other 2 corners of the room.');
      } else if (!isAreaType(type) && points.length === 4) {
        hideModal('measure-modal');
        points = [];
        currentAction = 'measure';
        redrawCanvas();
        updateStatus('Click two points for the ' + type + '.');
      }
    }

    document.getElementById('measure-btn').addEventListener('click', () => {
      pendingType = 'wall';
      document.getElementById('rect-type').value = 'wall';
      showFields('wall');
      currentAction = 'measure';
      points = [];
      updateStatus('Click two points to create a measurement rectangle.');
    });
    
    document.getElementById('clear-btn').addEventListener('click', async () => {
      if (confirm('Clear all annotations on this page?')) {
        try {
          const response = await fetch('/api/clear_annotations', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'}
          });
          const result = await response.json();
          if (result.success) {
            updateStatus(result.message);
            // Keep only scale reference in annotations
            annotations = annotations.filter(a => a.type === 'scale_reference');
            redrawCanvas();
          }
        } catch (error) {
          console.error('Error clearing annotations:', error);
        }
      }
    });
    
    document.getElementById('save-pdf-btn').addEventListener('click', async () => {
      updateStatus('Saving PDF...');
      try {
        const response = await fetch('/api/save_pdf', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'}
        });
        const result = await response.json();
        if (result.success) {
          updateStatus('PDF saved. Downloading...');
          // Trigger download
          window.location.href = result.download_url;
        } else {
          updateStatus('Error saving PDF: ' + result.error);
        }
      } catch (error) {
        console.error('Error saving PDF:', error);
        updateStatus('Error saving PDF');
      }
    });
    
    document.getElementById('save-excel-btn').addEventListener('click', async () => {
      updateStatus('Exporting data to Excel...');
      try {
        const response = await fetch('/api/save_excel', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'}
        });
        const result = await response.json();
        if (result.success) {
          updateStatus('Data exported. Downloading Excel file...');
          // Trigger download
          window.location.href = result.download_url;
        } else {
          updateStatus('Error exporting data: ' + (result.error || 'No data to export'));
        }
      } catch (error) {
        console.error('Error exporting data:', error);
        updateStatus('Error exporting data');
      }
    });
    
    // Scale modal handlers
    document.getElementById('confirm-scale-btn').addEventListener('click', async () => {
      const typed = document.getElementById('known-distance').value.trim()
        .replace(/[\u2018\u2019]/g, "'").replace(/[\u201C\u201D]/g, '"');
      const ft = typed.match(/^(\d+(?:\.\d+)?)\s*'\s*-?\s*(?:(\d+(?:\.\d+)?)\s*"?)?$/);
      const knownDistance = ft ? (Number(ft[1]) * 12 + Number(ft[2] || 0)) * 0.0254
                               : Number(typed);
      const span = Math.hypot(points[1][0] - points[0][0], points[1][1] - points[0][1]);
      if (span < 150 && !confirm('This scale line is very short, so results may be wrong. A long dimension is better. Use it anyway?')) {
        return;
      }
      if (isNaN(knownDistance) || knownDistance <= 0) {
        alert('Please enter a valid distance');
        return;
      }
      
      try {
        const response = await fetch('/api/set_scale', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({
            points: points,
            known_distance: knownDistance
          })
        });
        const result = await response.json();
        if (result.success) {
          document.getElementById('reset-scale-btn').disabled = false;
          document.getElementById('measure-btn').disabled = false;
          updateStatus(result.message);
          
          location.reload();
        }
      } catch (error) {
        console.error('Error setting scale:', error);
      }
    });
    
    document.getElementById('cancel-scale-btn').addEventListener('click', () => {
      hideModal('scale-modal');
      points = [];
      currentAction = null;
      redrawCanvas();
    });
    
    // Function to categorize activity type
function categorizeActivityType(type) {
  // Convert to lowercase for case-insensitive comparison
  const lowercaseType = type.toLowerCase();
  
  // Line-based activities
  const lineActivities = ['wall', 'door', 'window', 'panel'];
  
  // Area-based activities
  const areaActivities = ['floor', 'ceiling', 'pillar'];
  
  if (lineActivities.includes(lowercaseType)) {
    return 'line';
  } else if (areaActivities.includes(lowercaseType)) {
    return 'area';
  }
  
  // Default to area if not recognized
  return 'area';
}

// Modify the confirm measure button event listener
document.getElementById('confirm-measure-btn').addEventListener('click', async () => {
  const rectType = document.getElementById('rect-type').value || 'Unknown';
  const rectName = document.getElementById('rect-name').value || `Item ${annotations.filter(a => a.type !== 'scale_reference').length + 1}`;
  
  localStorage.setItem('parentArea', document.getElementById('parent-area').value.trim());
  // Categorize activity type
  const activityCategory = categorizeActivityType(rectType);
  
  try {
    const p1 = points[0];
    const p2 = points[1];
    const width = Math.abs(p2[0] - p1[0]);
    const height = Math.abs(p2[1] - p1[1]);
    
    // Calculate length based on canvas points
    const length = activityCategory === 'line' 
      ? Math.sqrt(width * width + height * height)  // Diagonal length for line
      : width;  // For area, use width as length
    
    const response = await fetch('/api/create_annotation', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        type: 'square',
        points: points,
        label: `${rectName} (${rectType})`,
        rect_type: rectType,
        rect_name: rectName,
        rect_height: activityCategory === 'area' ? height : 0,
        parent_area: document.getElementById('parent-area').value.trim(),
        comp_height: document.getElementById('comp-height').value,
        comp_thick: document.getElementById('comp-thick').value,
        cut_from: document.getElementById('cut-from').value,
        replicas: parseInt(document.getElementById('comp-qty').value) || 1,
        unit: activityCategory === 'line' ? 'running meter' : 'square meter'
      })
    });
    
    const result = await response.json();
    if (result.success) {
      updateStatus(result.message);
      
      location.reload();
    }
  } catch (error) {
    console.error('Error creating annotation:', error);
    updateStatus('Error creating annotation');
  }
});

    document.getElementById('cancel-measure-btn').addEventListener('click', () => {
      hideModal('measure-modal');
      points = [];
      currentAction = null;
      redrawCanvas();
    });
    
    // Update canvas click handler
    canvas.addEventListener('click', (event) => {
      if (!currentAction) return;
      
      const rect = canvas.getBoundingClientRect();
      let x = event.clientX - rect.left;
      let y = event.clientY - rect.top;

      // Straighten: if the 2nd click is within 10 degrees of horizontal
      // or vertical, make the line exactly straight
      if (points.length > 0 && (currentAction === 'area' || points.length === 1)) {
        const last = points[points.length - 1];
        const dx = Math.abs(x - last[0]);
        const dy = Math.abs(y - last[1]);
        if (dy <= dx * 0.176) y = last[1];
        else if (dx <= dy * 0.176) x = last[0];
      }
      
      // Add point
      points.push([x, y]);
      
      // Draw point marker
      ctx.beginPath();
      ctx.arc(x, y, 5, 0, 2 * Math.PI);
      ctx.fillStyle = 'orange';
      ctx.fill();
      
      if (currentAction === 'area') {
        if (points.length === 4) {
          document.getElementById('rect-type').value = pendingType;
          showFields(pendingType);
          document.getElementById('pixel-length-display').textContent = '4 corners selected';
          showModal('measure-modal');
          currentAction = null;
        }
      } else if (points.length === 2) {
        // Two points collected, proceed based on current action
        if (currentAction === 'setScale') {
          showModal('scale-modal');
        } else if (currentAction === 'measure') {
          // Show measure modal and pre-populate dimensions
          const p1 = points[0];
          const p2 = points[1];
          const width = Math.abs(p2[0] - p1[0]);
          const height = Math.abs(p2[1] - p1[1]);
          
          const m = Math.hypot(width, height) * {{ session.get('scale') or 0 }};
          document.getElementById('pixel-length-display').textContent = `Line length: ${m.toFixed(2)} m`;
          currentAction = null;
          
          showModal('measure-modal');
        }
      }
    });
    
    // Helper functions
    function updateStatus(message) {
      document.getElementById('status-bar').textContent = message;
    }
    
    function showModal(modalId) {
      document.getElementById(modalId).style.display = 'block';
    }
    
    function hideModal(modalId) {
      document.getElementById(modalId).style.display = 'none';
    }
    
    let labels = [];
    function addLabel(text, x, y, color) {
      // short text on the drawing; full details are in Preview Data
      labels.push({ text: text.split(' | ')[0].replace(/ \\((wall|door|window|panel|floor|ceiling|pillar)\\)/, ''), x, y, color });
    }
    function drawLabels() {
      const used = [];
      ctx.font = 'bold 12px Arial';
      for (const l of labels) {
        const w = ctx.measureText(l.text).width + 8;
        const x = Math.max(0, Math.min(l.x, canvas.width - w));
        let y = l.y - 18;
        const hits = () => used.some(u => x < u.x + u.w && x + w > u.x && y < u.y + 18 && y + 18 > u.y);
        for (let i = 0; i < 40 && hits(); i++) y += 19;
        used.push({ x, y, w });
        ctx.fillStyle = 'white';
        ctx.fillRect(x, y, w, 17);
        ctx.strokeStyle = l.color;
        ctx.lineWidth = 1;
        ctx.strokeRect(x, y, w, 17);
        ctx.fillStyle = l.color;
        ctx.fillText(l.text, x + 4, y + 13);
      }
      labels = [];
    }

    function redrawCanvas() {
      labels = [];
      // Clear canvas and redraw image
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      if (imageObj) {
        ctx.drawImage(imageObj, 0, 0, canvas.width, canvas.height);
        
        // Draw all annotations
        const Z = {{ zoom_level }};
        for (const saved of annotations) {
          const anno = { type: saved.type, label: saved.label,
                         points: saved.points.map(p => [p[0] * Z, p[1] * Z]) };
          if (anno.type === 'line') {
            drawLine(anno.points, anno.label);
          } else if (anno.type === 'square') {
            drawRect(anno.points, anno.label);
          } else if (anno.type === 'polygon') {
            ctx.beginPath();
            anno.points.forEach((p, i) => i ? ctx.lineTo(p[0], p[1]) : ctx.moveTo(p[0], p[1]));
            ctx.closePath();
            ctx.fillStyle = 'rgba(37, 99, 235, 0.2)';
            ctx.fill();
            ctx.strokeStyle = '#2563eb';
            ctx.lineWidth = 2;
            ctx.stroke();
            ctx.font = '12px Arial';
            ctx.fillStyle = 'blue';
            addLabel(anno.label, anno.points[0][0] + 4, anno.points[0][1] + 22, '#1d4ed8');
          } else if (anno.type === 'scale_reference') {
            drawScaleLine(anno.points, anno.label);
          }
        }
        
        drawLabels();

        // Draw current points if any
        for (const point of points) {
          ctx.beginPath();
          ctx.arc(point[0], point[1], 5, 0, 2 * Math.PI);
          ctx.fillStyle = 'orange';
          ctx.fill();
        }
      }
    }
    
    function drawLine(points, label) {
      if (points.length !== 2) return;
      
      const [start, end] = points;
      
      // Draw line
      ctx.beginPath();
      ctx.moveTo(start[0], start[1]);
      ctx.lineTo(end[0], end[1]);
      ctx.strokeStyle = 'red';
      ctx.lineWidth = 2;
      ctx.stroke();
      
      // Draw label
      if (label) {
        ctx.font = '12px Arial';
        ctx.fillStyle = 'blue';
        addLabel(label, start[0], start[1] - 5, '#1d4ed8');
      }
    }
    
    function drawScaleLine(points, label) {
      if (points.length !== 2) return;
      
      const [start, end] = points;
      
      // Draw dashed line
      ctx.beginPath();
      ctx.setLineDash([5, 3]);
      ctx.moveTo(start[0], start[1]);
      ctx.lineTo(end[0], end[1]);
      ctx.strokeStyle = 'purple';
      ctx.lineWidth = 2;
      ctx.stroke();
      ctx.setLineDash([]);
      
      // Draw endpoints
      ctx.beginPath();
      ctx.arc(start[0], start[1], 4, 0, 2 * Math.PI);
      ctx.arc(end[0], end[1], 4, 0, 2 * Math.PI);
      ctx.fillStyle = 'purple';
      ctx.fill();
      
      // Draw label
      if (label) {
        ctx.font = '12px Arial';
        ctx.fillStyle = 'purple';
        addLabel(label, (start[0] + end[0]) / 2, (start[1] + end[1]) / 2 - 8, '#1d4ed8');
      }
    }
    
    function drawRect(points, label) {
      if (points.length !== 2) return;
      
      const [p1, p2] = points;
      
      // Calculate dimensions
      const x = Math.min(p1[0], p2[0]);
      const y = Math.min(p1[1], p2[1]);
      const width = Math.abs(p2[0] - p1[0]);
      const height = Math.abs(p2[1] - p1[1]);
      
      // Draw rectangle
      ctx.beginPath();
      ctx.rect(x, y, width, height);
      ctx.strokeStyle = 'green';
      ctx.lineWidth = 2;
      ctx.stroke();
      
      // Draw label
      if (label) {
        ctx.font = '12px Arial';
        ctx.fillStyle = 'blue';
        addLabel(label, x, y - 5, '#1d4ed8');
      }
    }
    
    // Load page image
    function loadPageImage() {
      const imgUrl = "/get_page_image/{{ page_num }}?z={{ zoom_level }}";
      imageObj = new Image();
      imageObj.onload = function() {
        // Set canvas size based on image
        canvas.width = this.width;
        canvas.height = this.height;
        redrawCanvas();
      };
      imageObj.src = imgUrl;
      updateStatus("Page loaded. Ready for annotations.");
    }
    
    // Keyboard shortcuts
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') {
        // Cancel current action
        if (currentAction) {
          currentAction = null;
          points = [];
          redrawCanvas();
          updateStatus('Action cancelled.');
        }
        // Close any open modal
        hideModal('scale-modal');
        hideModal('measure-modal');
      }
    });
    
    // Initialize
    loadPageImage();
  </script>
<div id="toast" style="display:none;position:fixed;top:110px;left:50%;transform:translateX(-50%);background:#222;color:#fff;padding:14px 22px;border-radius:8px;font-size:18px;z-index:9999;pointer-events:none;"></div>
<script>
(function () {
  var box = document.getElementById('toast'), timer;
  function toast(text) {
    box.textContent = text;
    box.style.display = 'block';
    clearTimeout(timer);
    timer = setTimeout(function () { box.style.display = 'none'; }, 3500);
  }
  var help = {
    'set-scale-btn': 'Set Scale is ON. Click two ends of a known length.',
    'measure-btn': 'Measure is ON. Click two points on the drawing.'
  };
  document.querySelectorAll('button').forEach(function (b) {
    b.addEventListener('click', function () {
      toast(help[b.id] || 'Clicked: ' + b.textContent.trim());
    });
  });
  // Also pop up every message that appears in the bottom bar
  var bar = document.getElementById('status-bar');
  new MutationObserver(function () { toast(bar.textContent.trim()); })
    .observe(bar, { childList: true, characterData: true, subtree: true });
})();
</script>
</body>
</html>
"""

if __name__ == "__main__":
    app.run(debug=True, port=5000)