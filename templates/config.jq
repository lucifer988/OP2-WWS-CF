# 只在已校验的上游模板上改动明确的配置项。
$p[0] as $q | ($role=="server") as $srv |
($srv and $q.proto=="wss") as $tls |
(if $q.proto=="tcp" then "/" else "/tun" end) as $path |
(if $q.edge=="" then "" else "["+$q.edge+"]" end) as $edge |
.concurrent=$threads | .cdn=[0,0] |
.ip={"public":(if $srv then $q.origin else "0.0.0.0" end),"interface":"0.0.0.0"} |
.vmem={size:0,path:""} |
.key["protocol-key"]=$q.protocolKey | .key["transport-key"]=$q.transportKey |
.key.plaintext=false |
.tcp.listen.port=(if $srv and $q.proto=="tcp" then $q.port else 0 end) |
.udp.listen.port=0 | .udp.static.servers=[] |
.websocket.host=$q.host | .websocket.path=$path |
.websocket.listen.ws=(if $tls then 20080 elif $srv and $q.proto=="ws" then $q.port else 0 end) |
.websocket.listen.wss=(if $tls then $q.port else 0 end) |
del(.websocket["verify-peer"]) | .websocket.ssl["verify-peer"]=true |
.websocket.ssl["certificate-file"]=(if $tls then $dir+"/origin.pem" else "" end) |
.websocket.ssl["certificate-chain-file"]=.websocket.ssl["certificate-file"] |
.websocket.ssl["certificate-key-file"]=(if $tls then $dir+"/origin.key" else "" end) |
.websocket.ssl["certificate-key-password"]="" |
.websocket.http.request={} | .websocket.http.response={} |
.server.backend="" | .server["backend-key"]="" | .server.mapping=false | .server.log="" |
# Clear the sample client QoS value. Independent server policies remain in force.
.client.bandwidth=0 |
.client.guid=$q.guid |
.client.server=(if ($srv|not) and $q.proto=="wss" then "ws://"+$q.host+"[127.0.0.1]:11081/tun" else ($q.proto+"://"+$q.host+$edge+":"+($q.port|tostring)+$path) end) |
.client["server-proxy"]="" | .client.mappings=[] | .client.routes=[] |
.client["paper-airplane"].tcp=false |
.client["http-proxy"]={bind:"127.0.0.1",port:0} |
.client["socks-proxy"]={bind:"127.0.0.1",port:(if $srv then 0 else 11080 end),username:"",password:""}
