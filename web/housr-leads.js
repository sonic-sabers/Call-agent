"use strict";
const $ = id => document.getElementById(id);
function detail(doc) {
  const esc = doc.escalation;
  $("summary").textContent = (esc ? `FOLLOW-UP NEEDED: ${esc.name}, ${esc.email}, "${esc.issue}". ` : "") + doc.summary;
  $("fields").replaceChildren();
  for (const [key,value] of Object.entries(doc.fields)) {
    const row=document.createElement("div"),term=document.createElement("dt"),text=document.createElement("dd");
    term.textContent=key.replaceAll("_"," ");text.textContent=value;row.append(term,text);$("fields").append(row);
  }
  $("transcript").replaceChildren();
  for (const turn of doc.turns) {
    const row=document.createElement("div"),label=document.createElement("b"),text=document.createElement("span");
    row.className=`turn ${turn.role}`;label.textContent=turn.role === "user" ? "Caller" : "Housr";text.textContent=turn.content;row.append(label,text);$("transcript").append(row);
  }
  $("detail").showModal();
}
async function load() {
  $("refresh").disabled=true;
  try {
    const params=new URLSearchParams({city:$("city").value,source:$("source").value});
    const response=await fetch("/housr/api/leads?"+params);
    if (!response.ok) throw new Error("Could not load enquiries");
    const {leads}=await response.json();
    $("total").textContent=leads.length;
    $("qualified").textContent=leads.filter(doc=>doc.qualified).length;
    $("partial").textContent=leads.filter(doc=>doc.intent === "housing" && !doc.qualified && !doc.opted_out).length;
    $("leads").replaceChildren();
    for (const doc of leads) {
      const row=document.createElement("tr");
      for (const text of [doc.city+(doc.fields.area ? " / "+doc.fields.area : ""),(doc.escalation ? "Follow-up needed \u00b7 " : "") + (doc.fields.room_type || doc.intent),`${doc.source} / ${doc.line.virtual_number}`,`${doc.score}/100 · ${doc.label}`,new Date(doc.updated_at).toLocaleString()]) {
        const cell=document.createElement("td");cell.textContent=text;row.append(cell);
      }
      const cell=document.createElement("td"),button=document.createElement("button");
      button.textContent="View call";button.onclick=()=>detail(doc);cell.append(button);row.append(cell);$("leads").append(row);
    }
    $("status").textContent=leads.length ? `${leads.length} saved enquiries. Updated ${new Date().toLocaleTimeString()}.` : "No enquiries yet. Start a Housr call or send a test message.";
  } catch (error) { $("status").textContent=error.message; }
  finally { $("refresh").disabled=false; }
}
$("refresh").onclick=load;$("city").onchange=load;$("source").onchange=load;$("close").onclick=()=>$("detail").close();
load();setInterval(load,10000);
