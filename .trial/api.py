import json,sys
from http.server import *
CMDS=json.load(open(sys.argv[1]))
class H(BaseHTTPRequestHandler):
    def log_message(s,*a):pass
    def do_GET(s):s.send_response(404);s.end_headers()
    def do_POST(s):
        b=json.loads(s.rfile.read(int(s.headers.get("content-length",0))) or b"{}")
        if "messages" not in b or "count_tokens" in s.path:
            s.send_response(200);s.send_header("content-type","application/json");s.end_headers();s.wfile.write(b'{"input_tokens":1}');return
        done=[c for m in b["messages"] if isinstance(m["content"],list) for c in m["content"] if c.get("type")=="tool_result"];n=len(done)
        if n and b.get("tools"):
            t=done[-1]["content"];t=t if isinstance(t,str) else "".join(x.get("text","") for x in t)
            print(CMDS[n-1],"ERROR" if done[-1].get("is_error") else "OK",t[:120].replace("\n"," | "),flush=True)
        s.send_response(200);s.send_header("content-type","text/event-stream");s.end_headers()
        ev=lambda t,d:s.wfile.write(f"event: {t}\ndata: {json.dumps({'type':t,**d})}\n\n".encode())
        ev("message_start",{"message":{"id":f"msg_{n}","type":"message","role":"assistant","model":b.get("model"),"content":[],"stop_reason":None,"stop_sequence":None,"usage":{"input_tokens":1,"output_tokens":1}}})
        if b.get("tools") and n<len(CMDS):
            ev("content_block_start",{"index":0,"content_block":{"type":"tool_use","id":f"toolu_{n}","name":CMDS[n][0],"input":{}}})
            ev("content_block_delta",{"index":0,"delta":{"type":"input_json_delta","partial_json":json.dumps(CMDS[n][1])}});st="tool_use"
        else:
            ev("content_block_start",{"index":0,"content_block":{"type":"text","text":""}});ev("content_block_delta",{"index":0,"delta":{"type":"text_delta","text":"done"}});st="end_turn"
        ev("content_block_stop",{"index":0});ev("message_delta",{"delta":{"stop_reason":st,"stop_sequence":None},"usage":{"output_tokens":1}});ev("message_stop",{})
ThreadingHTTPServer(("127.0.0.1",int(sys.argv[2])),H).serve_forever()
