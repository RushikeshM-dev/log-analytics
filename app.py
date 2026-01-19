"""
LogSphere Agent - Cloud Log Analytics with Multi-Agent Pipeline
"""
from flask import Flask, render_template, request, jsonify, send_from_directory
from flask import send_file, abort
from datetime import datetime
import os
import io
from pathlib import Path
from werkzeug.utils import secure_filename

import config
import utils
from agents.sentinel import validate_file, validate_local_folder
from agents.ledger import Ledger
from agents.nexus import Nexus
from agents.oracle import Oracle
from agents.cipher import Cipher
from agents.prism import Prism
from agents.chat_assistant import ChatAssistant

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = config.MAX_UPLOAD_SIZE
app.config['UPLOAD_FOLDER'] = config.RAW_DIR

# Initialize agents
ledger = Ledger(config.DB_PATH)
nexus = Nexus(config.INDEX_DIR, ledger)
oracle = Oracle(nexus)
cipher = Cipher(ledger)
prism = Prism(ledger)
chat_assistant = ChatAssistant(ledger)


@app.route('/')
def index():
    """Home page - redirect to dashboard"""
    return render_template('dashboard.html')


@app.route('/upload', methods=['GET', 'POST'])
def upload():
    """Upload logs page"""
    if request.method == 'GET':
        return render_template('upload.html')
    
    results = []
    
    # Handle file uploads
    try:
        if 'files' not in request.files:
            return jsonify({'error': 'No files provided', 'results': []}), 400
        
        files = request.files.getlist('files')
        
        if not files or all(f.filename == '' for f in files):
            return jsonify({'error': 'No files selected', 'results': []}), 400
        
        for file in files:
            if file.filename == '' or file.filename is None:
                continue
            
            try:
                filename = secure_filename(file.filename)
                file_bytes = file.read()
                
                if len(file_bytes) == 0:
                    results.append({
                        'filename': filename,
                        'status': 'rejected',
                        'reason': 'Empty file'
                    })
                    continue
                
                # Validate with Sentinel
                validation = validate_file(filename, file_bytes)
                
                if not validation['valid']:
                    results.append({
                        'filename': filename,
                        'status': 'rejected',
                        'reason': ', '.join(validation['reasons'])
                    })
                    continue
                
                # Save raw file
                raw_path = os.path.join(config.RAW_DIR, filename)

                with open(raw_path, 'wb') as f:
                    f.write(file_bytes)
                
                # Record in Ledger
                file_id = ledger.record_file(
                    filename,
                    validation['size'],
                    validation['type'],
                    validation.get('cloud_type')
                )
                
                # Process file
                try:
                    events = process_file(filename, file_bytes, validation, ledger, file_id=file_id)
                
                # Update status
                    ledger.update_file_status(file_id, 'processed', event_count=len(events))
                    
                    if not events:
                        ledger.update_file_status(file_id, 'processed', event_count=0)
                        results.append({
                            'filename': filename,
                            'status': 'success',
                            'events': 0,
                            'cloud_type': validation.get('cloud_type', 'unknown'),
                            'message': 'No events extracted'
                        })
                        continue
                    
                    # Save processed events
                    base_name = os.path.splitext(filename)[0]
                    processed_path = os.path.join(config.PROCESSED_DIR, f"{base_name}.jsonl")
                    with open(processed_path, 'w', encoding='utf-8') as f:
                        for event in events:
                            f.write(utils.json.dumps(event) + '\n')


                    results.append({
                        'filename': filename,
                        'status': 'success',
                        'events': len(events),
                        'cloud_type': validation.get('cloud_type', 'unknown')
                    })
                except Exception as e:
                    error_msg = str(e)
                    ledger.update_file_status(file_id, 'error', error_msg)
                    results.append({
                        'filename': filename,
                        'status': 'error',
                        'reason': error_msg
                    })
            except Exception as e:
                results.append({
                    'filename': file.filename if file.filename else 'unknown',
                    'status': 'error',
                    'reason': str(e)
                })
    
    except Exception as e:
        return jsonify({'error': f'Upload failed: {str(e)}', 'results': results}), 500
    
    return jsonify({'results': results, 'total': len(results)})


@app.route('/upload/local', methods=['POST'])
def upload_local():
    """Import from local folder (INCOMING_DIR) exactly once per file"""
    folder_validation = validate_local_folder(config.INCOMING_DIR)

    if not folder_validation['valid']:
        return jsonify({'error': folder_validation['reason']}), 400

    results = []

    for file_info in folder_validation['files']:
        filename = file_info['name']
        try:
            # 1) Skip if this filename already exists in Ledger
            existing = ledger.get_file_by_name(filename)
            if existing:
                results.append({
                    'filename': filename,
                    'status': 'skipped',
                    'reason': 'Already processed (exists in ledger)'
                })
                continue

            with open(file_info['path'], 'rb') as f:
                file_bytes = f.read()

            # Validate
            validation = validate_file(filename, file_bytes)
            if not validation['valid']:
                results.append({
                    'filename': filename,
                    'status': 'rejected',
                    'reason': ', '.join(validation['reasons'])
                })
                continue

            # Record file once
            file_id = ledger.record_file(
                filename,
                validation['size'],
                validation['type'],
                validation.get('cloud_type')
            )

            # Process file (this writes events ONCE via process_file)
            events = process_file(filename, file_bytes, validation, ledger, file_id=file_id)

            # Update status
            ledger.update_file_status(file_id, 'processed', event_count=len(events))

            # Save processed JSONL (base name)
            base_name = os.path.splitext(filename)[0]
            processed_path = os.path.join(config.PROCESSED_DIR, f'{base_name}.jsonl')
            os.makedirs(config.PROCESSED_DIR, exist_ok=True)
            with open(processed_path, 'w', encoding='utf-8') as f:
                for event in events:
                    f.write(utils.json.dumps(event) + '\n')

            results.append({
                'filename': filename,
                'status': 'success',
                'events': len(events),
                'cloud_type': validation.get('cloud_type', 'other')
            })

        except Exception as e:
            results.append({
                'filename': filename,
                'status': 'error',
                'reason': str(e)
            })

    return jsonify({'results': results})


@app.route('/status')
def status():
    """Processing status page"""
    files = ledger.list_files()
    index_meta = ledger.get_latest_index_meta()
    
    return render_template('status.html', files=files, index_meta=index_meta)


@app.route('/view-file/<filename>')
def view_file(filename):
    """View raw/processed log file content in browser"""
    base_name, ext = os.path.splitext(filename)

    candidates = [
        os.path.join(config.PROCESSED_DIR, f"{base_name}.jsonl"),
        os.path.join(config.PROCESSED_DIR, filename),
        os.path.join(config.RAW_DIR, filename),
        os.path.join(config.INCOMING_DIR, filename),
    ]

    file_path = None
    for path in candidates:
        if os.path.exists(path):
            file_path = path
            break

    if not file_path:
        return jsonify({'error': f'File \"{filename}\" not found'}), 404

    try:
        with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()
        return render_template('view_file.html', filename=filename, content=content, path=file_path)
    except Exception as e:
        return jsonify({'error': f'Failed to read file: {str(e)}'}), 500



@app.route('/view-file/by-id/<int:file_id>')
def view_file_by_id(file_id):
    """
    View a file by its Ledger ID in the browser (no download).
    Tries PROCESSED_DIR JSONL, then PROCESSED exact, RAW_DIR, INCOMING_DIR.
    """
    file = ledger.get_file(file_id)
    if not file:
        abort(404, description=f"File with ID {file_id} not found in ledger.")

    filename = file['filename']
    base_name, ext = os.path.splitext(filename)

    candidates = [
        os.path.join(config.PROCESSED_DIR, f"{base_name}.jsonl"),
        os.path.join(config.PROCESSED_DIR, filename),
        os.path.join(config.RAW_DIR, filename),
        os.path.join(config.INCOMING_DIR, filename),
    ]

    file_path = None
    for path in candidates:
        if os.path.exists(path):
            file_path = path
            break

    if not file_path:
        abort(404, description=f"File '{filename}' not found in RAW / PROCESSED / INCOMING directories.")

    try:
        with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()
        # Reuse same template used by /view-file
        return render_template('view_file.html', filename=filename, content=content, path=file_path)
    except Exception as e:
        return jsonify({'error': f'Failed to read file: {str(e)}'}), 500


@app.route('/index/build', methods=['POST'])
def build_index():
    """Build/refresh index with Nexus"""
    try:
        result = nexus.build_index(config.PROCESSED_DIR)
        return jsonify(result)
    except Exception as e:
        return jsonify({'success': False, 'reason': str(e)}), 500


@app.route('/search')
def search_page():
    """Search & explore page"""
    return render_template('search.html')


@app.route('/api/search', methods=['POST'])
def api_search():
    """Search API with Oracle"""
    data = request.get_json() or {}
    query = data.get('query', '')
    
    if not query:
        return jsonify({'success': False, 'reason': 'No query provided'}), 400
    
    filters = {}
    if data.get('level'):
        filters['level'] = data['level']
    if data.get('service'):
        filters['service'] = data['service']
    if data.get('time_from'):
        filters['time_from'] = data['time_from']
    if data.get('time_to'):
        filters['time_to'] = data['time_to']
    if data.get('file_id'):
        filters['file_id'] = data['file_id']
    if data.get('cloud_provider'):
        filters['cloud_provider'] = data['cloud_provider']

    top_n = data.get('top_n', config.SEARCH_RESULT_LIMIT)
    
    result = oracle.search(query, top_n=top_n, filters=filters if filters else None)
    return jsonify(result)


@app.route('/insights')
def insights_page():
    """Insights & recommendations page"""
    return render_template('insights.html')


@app.route('/api/insights')
def api_insights():
    """Insights API with Cipher"""
    try:
        insights = cipher.compute_insights()
        return jsonify(insights)
    except Exception as e:
        return jsonify({'success': False, 'reason': str(e)}), 500


@app.route('/dashboard')
def dashboard():
    """Dashboard page"""
    return render_template('dashboard.html')


@app.route('/api/dashboard')
def api_dashboard():
    """Dashboard data API with Prism"""
    try:
        data = prism.get_dashboard_data()
        return jsonify(data)
    except Exception as e:
        return jsonify({'error': str(e)}), 500



@app.route('/api/files')
def api_files():
    """Get list of all tracked files"""
    try:
        files = ledger.list_files()
        return jsonify({'files': files})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/index/status')
def api_index_status():
    """Get index build status"""
    try:
        index_meta = ledger.get_latest_index_meta()
        exists = index_meta is not None
        last_build = index_meta.get('build_time') if index_meta else None
        return jsonify({
            'exists': exists,
            'last_build': last_build,
            'doc_count': index_meta.get('doc_count', 0) if index_meta else 0
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/agents')
def api_agents():
    """Agent activity API"""
    try:
        activity = prism.get_agent_activity()
        return jsonify(activity)
    except Exception as e:
        return jsonify({'error': str(e)}), 500




@app.route('/api/plugins', methods=['GET', 'POST'])
def api_plugins():
    """Get or create plugin configurations"""
    if request.method == 'GET':
        try:
            plugins = ledger.get_plugins()
            return jsonify({'plugins': plugins, 'success': True})
        except Exception as e:
            return jsonify({'error': str(e), 'success': False}), 500
    
    elif request.method == 'POST':
        try:
            data = request.json
            plugin_type = data.get('plugin_type')
            config = data.get('config', {})
            
            # Extract plugin name from config
            plugin_name = config.get('pluginName') or config.get('webhookName') or config.get('apiName') or config.get('sharepointName') or f"{plugin_type} Plugin"
            
            # Store in database
            plugin_id = ledger.save_plugin(plugin_type, plugin_name, config)
            
            return jsonify({
                'success': True,
                'message': 'Plugin saved successfully',
                'plugin_id': plugin_id
            })
        except Exception as e:
            return jsonify({'error': str(e), 'success': False}), 500


@app.route('/api/plugins/<int:plugin_id>', methods=['DELETE'])
def delete_plugin(plugin_id):
    """Delete a plugin configuration"""
    try:
        success = ledger.delete_plugin(plugin_id)
        if success:
            return jsonify({'success': True, 'message': 'Plugin deleted successfully'})
        else:
            return jsonify({'success': False, 'error': 'Plugin not found'}), 404
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# Plugin execution progress storage
plugin_progress = {}


@app.route('/api/plugins/<int:plugin_id>/execute', methods=['GET', 'POST'])
def execute_plugin_route(plugin_id):
    """Execute a plugin to fetch data"""
    try:
        from agents import plugin_executor
        import threading
        import uuid

        plugins = ledger.get_plugins()
        plugin = next((p for p in plugins if p['id'] == plugin_id), None)
        if not plugin:
            return jsonify({'success': False, 'error': 'Plugin not found'}), 404

        exec_id = str(uuid.uuid4())
        plugin_progress[exec_id] = {'percent': 0, 'message': 'Initializing...', 'done': False}

        def progress_callback(percent, message):
            plugin_progress[exec_id] = {
                'percent': percent,
                'message': message,
                'done': percent >= 100
            }

        def execute_in_thread():
            result = plugin_executor.execute_plugin(
                plugin_id,
                plugin['plugin_type'],
                plugin['config'],
                progress_callback
            )

            plugin_progress[exec_id]['result'] = result
            plugin_progress[exec_id]['done'] = True

            if result.get('success'):
                try:
                    content = result.get('content', '')
                    source = result.get('source', 'plugin')
                    filename = f"{source}_{plugin_id}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"

                    # 1) First landing: INCOMING_DIR (as your upload page hints)
                    incoming_path = os.path.join(config.INCOMING_DIR, filename)
                    os.makedirs(config.INCOMING_DIR, exist_ok=True)
                    with open(incoming_path, 'w', encoding='utf-8') as f:
                        f.write(content)

                    # 2) Optionally record in progress info (for UI toast only)
                    plugin_progress[exec_id]['filename'] = filename
                    plugin_progress[exec_id]['message'] = f"Saved to incoming: {filename}"
                    # DO NOT:
                    # - validate_file
                    # - record_file
                    # - process_file
                    # - write RAW_DIR
                    # - write PROCESSED_DIR
                except Exception as e:
                    plugin_progress[exec_id]['error'] = f'Failed to save incoming file: {str(e)}'


        thread = threading.Thread(target=execute_in_thread)
        thread.daemon = True
        thread.start()

        return jsonify({
            'success': True,
            'execution_id': exec_id,
            'message': 'Plugin execution started'
        })

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/plugins/progress/<execution_id>')
def get_plugin_progress(execution_id):
    """Get plugin execution progress"""
    if execution_id not in plugin_progress:
        return jsonify({'error': 'Execution not found'}), 404
    
    progress_data = plugin_progress[execution_id]
    return jsonify(progress_data)


def process_file(filename, file_bytes, validation, ledger, file_id=None):
    """
    Parse logs and return RAW events, normalized and error-flagged.
    AWS and Azure errors are detected before noise filtering.
    Critical errors are preserved from noise filtering.
    """
    import utils
    file_type = validation['type']
    cloud_type = validation.get('cloud_type', 'other')

    # ZIP handling
    if file_type == 'zip':
        extracted = utils.extract_zip(file_bytes)
        all_events = []
        for f in extracted:
            sub_validation = validate_file(f['filename'], f['content'])
            if sub_validation['valid']:
                sub_events = process_file(
                    f['filename'],
                    f['content'],
                    sub_validation,
                    ledger,
                    file_id=file_id  # or None, depending on how you want to track nested
                )
                all_events.extend(sub_events)
        return all_events

    # Parsing
    if file_type == 'json':
        raw_events = utils.parse_json_logs(file_bytes, filename)
    elif file_type == 'csv':
        raw_events = utils.parse_csv_logs(file_bytes, filename)
    else:
        raw_events = utils.parse_plain_logs(file_bytes, filename)

    if not raw_events:
        return []

    # Normalize + flag errors
    normalized_events = []
    for ev in raw_events:
        if not isinstance(ev, dict):
            continue

        normalized = ev.copy()
        normalized['_filename'] = filename
        normalized['_cloud_provider'] = cloud_type

        if cloud_type == 'aws':
            normalized.setdefault('service', ev.get('resourceType', 'aws'))
            normalized.setdefault('operation', ev.get('operation'))
            normalized.setdefault('region', ev.get('region'))
        elif cloud_type == 'azure':
            normalized.setdefault('service', ev.get('eventName', 'azure'))
            normalized.setdefault('operation', ev.get('operationId'))
            normalized.setdefault('region', ev.get('location'))

        message_text = str(ev.get("message", "")).lower()
        raw_status = ev.get("status", "")
        status = str(raw_status).strip().lower()
        explicit_level = str(ev.get("level", "")).strip().upper()

        # Respect normalized level from utils, but allow upgrades:
        if explicit_level in ["ERROR", "ERR", "SEVERE", "FATAL", "CRITICAL"]:
            normalized["level"] = "ERROR"
        elif explicit_level in ["WARN", "WARNING"]:
            normalized["level"] = "WARNING"
        else:
            # Default to whatever normalize_event decided, or INFO
            normalized["level"] = explicit_level or "INFO"
 
        normalized_events.append(normalized)

    # Separate critical vs normal and filter noise
    critical_events = [e for e in normalized_events if e.get('level') == 'ERROR']
    normal_events = [e for e in normalized_events if e.get('level') != 'ERROR']
    filtered_normal_events = utils.filter_noise(normal_events, config.NOISE_PATTERNS)
    normalized_events = critical_events + filtered_normal_events

    # Ensure file_id exists once
    if file_id is None:
        file_id = ledger.record_file(
            filename,
            len(file_bytes),
            validation['type'],
            cloud_type
        )

    for e in normalized_events:
        e['file_id'] = file_id

    # Single write to Ledger
    ledger.add_raw_events(normalized_events, cloud_type, file_id)

    print(f"[DEBUG] {len(critical_events)} critical events detected in {filename}")

    return normalized_events


@app.route('/api/chat', methods=['POST'])
def api_chat():
    """AI Chat Assistant endpoint"""
    try:
        data = request.json
        user_message = data.get('message', '').strip()
        
        if not user_message:
            return jsonify({
                'success': False,
                'error': 'Message cannot be empty'
            }), 400
        
        # Process message with chat assistant
        response_text = chat_assistant.process_message(user_message)
        
        return jsonify({
            'success': True,
            'response': response_text,
            'timestamp': datetime.utcnow().isoformat()
        })
        
    except Exception as e:
        print(f"Chat error: {str(e)}")
        return jsonify({
            'success': False,
            'error': 'Failed to process message',
            'details': str(e)
        }), 500


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=config.APP_PORT, debug=True)
