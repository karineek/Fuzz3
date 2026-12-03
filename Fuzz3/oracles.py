from pathlib import Path
from collections import Counter
import math
import json
import os
import ast

# For statistical test oracles
from scipy.stats import chi2_contingency
from scipy.spatial.distance import jensenshannon
from scipy.stats import entropy, ks_2samp, chisquare, wilcoxon, anderson_ksamp

def dummy_oracle(seed, results_map: dict[str, list[str]]):
    for func_name, outputs in results_map.items():
        print(f"Results for {func_name}: {outputs}")
    return 0


def entropy_oracle(seed, results_map: dict[str, tuple[str, str]]):
    # Check which observer we used.
    if "entropy_observer" in results_map:
        data = results_map["entropy_observer"]
    elif "entropy_sliding_window_observer" in results_map:
        data = results_map["entropy_sliding_window_observer"]
    else:
        raise ValueError("No entropy observer data found")

    inputs = data[0]
    outputs = data[1]
    n = len(inputs)
    if n != len(outputs):
        return 0, 0, 0, 0

    # Then the code as is!
    distribution = Counter(outputs)
    probabilities_output = []
    entropy_prob_output = []

    distribution_inputs = Counter(inputs)
    probabilities_inputs = []
    entropy_prob_inputs = []

    for i in set(outputs):
        count = distribution.get(i)
        probability_i = count / n
        probabilities_output.append(probability_i)
        entropy_prob_output.append(probability_i * math.log2(probability_i))

    for i in set(inputs):
        count = distribution_inputs.get(i)
        probability_j = count / n
        probabilities_inputs.append(probability_j)
        entropy_prob_inputs.append(probability_j * math.log2(probability_j))

    entropy_output = sum(entropy_prob_output)
    entropy_input = sum(entropy_prob_inputs)
    return -entropy_input, -entropy_output, len(distribution), n


# Version 1: we calculate local entropy
def local_entropy_oracle(seed, results_map: dict[str, tuple[str, str]]):
    # Check which observer we used.
    if "local_entropy_observer" in results_map:
        data = results_map["local_entropy_observer"]
    else:
        raise ValueError("No local entropy observer data found")

    inputs = data[0]
    outputs = data[1]
    n = 0
    for run_input in reversed(inputs):
        if n == 1024 or run_input != inputs[-1]:
            break
        n += 1
    if n > len(outputs):
        return 0, 0, 0, 0
    inputs = list(inputs)[len(inputs) - n:]
    outputs = list(outputs)[len(outputs) - n:]

    ####################################
    # Then we compute entropy as before:
    ####################################
    
    # Then the code as is!
    distribution = Counter(outputs)
    probabilities_output = []
    entropy_prob_output = []

    for i in set(outputs):
        count = distribution.get(i)
        probability_i = count / n
        probabilities_output.append(probability_i)
        entropy_prob_output.append(probability_i * math.log2(probability_i))

    entropy_output = sum(entropy_prob_output)
    return -0.0, -entropy_output, len(distribution), n


# Version 2: we return statistical results 
def local_majority_oracle(seed, results_map: dict[str, tuple[str, str]]):
    # Check which observer we used.
    if "local_entropy_observer" in results_map:
        data = results_map["local_entropy_observer"]
    else:
        raise ValueError("No local entropy observer data found")

    inputs = data[0]
    outputs = data[1]
    n = 0
    for run_input in reversed(inputs):
        if n == 1024 or run_input != inputs[-1]:
            break
        n += 1
    if n > len(outputs):
        return -1 # Dead-end case, something went wrong.

    # Continue if all okay
    outputs = list(outputs)[len(outputs) - n:]
    if not outputs:
        return -2 # Something went wrong internally.
    #return 0 if all(output == outputs[0] for output in outputs) else 1

    if all(output == outputs[0] for output in outputs):
        return 0

    print(f">> (Fuzz3, oracles:local_majority_oracle) Detected differing outputs.")
    return 1

################################################################
# Debugging of the statistical oracles: https://colab.research.google.com/drive/1Wwwht85zu_HHAsIbhhjjIA1O55BCvLsz?usp=sharing
# Debugging of the format alignment is here: https://colab.research.google.com/drive/19zVtC5FSKH60PkYUo8wgJC_659nwLZGc?usp=sharing

# Helper function - plain
def _align_distributions_plain(before, after):
    if isinstance(before, str) or isinstance(after, str):
        # 1. Already lists
        if isinstance(before, list) and isinstance(after, list):
            return before, after

        # 3. JSON
        try:
            p = json.loads(before)
            q = json.loads(after)

            if isinstance(p, dict) and isinstance(q, dict):
                # Thrust reduce_by_key style
                ind_p = False
                ind_q = False
                if ("keys" in p and "values" in p):
                    p = p["keys"]["data"] + p["values"]["data"]
                    ind_p = True
                elif "data" in p:
                    p = p["data"]
                    ind_p = True
                elif (p.get("type") == "scalar" and "value" in p):
                    p = [p["value"]] 
                    ind_p = True

                if ("keys" in q and "values" in q):
                    q = q["keys"]["data"] + q["values"]["data"]
                    ind_q = True
                elif "data" in q:
                    q = q["data"]
                    ind_q = True
                elif (q.get("type") == "scalar" and "value" in q):
                    q = [q["value"]] 
                    ind_q = True
                
                if ind_p and ind_q:
                    #print (p)
                    return p, q

            if not isinstance(p, dict) and not isinstance(q, dict):
                return p, q

        except Exception:
            pass

        return None, None

    else: # Not a string!
        # For GPU execution
        if isinstance(output_before, dict) and "data" in output_before:
            output_before = output_before["data"]
        elif isinstance(output_before, dict) and "keys" in output_before and "values" in output_before:
            output_before = output_before["keys"]["data"] + output_before["values"]["data"]
        elif isinstance(output_before, dict) and "value" in output_before:
            output_before = [output_before["value"]]
        
        if isinstance(output_after, dict) and "data" in output_after:
            output_after = output_after["data"]
        elif isinstance(output_after, dict) and "keys" in output_after and "values" in output_after:
            output_after = output_after["keys"]["data"] + output_after["values"]["data"]
        elif isinstance(output_after, dict) and "value" in output_after:
            output_after = [output_after["value"]]

        if isinstance(output_before, str) or isinstance(output_after, str):
            p, q = _align_distributions_plain(output_before, output_after) # a second call...
        else:
            p = output_before
            q = output_after
            
        return p, q
        
# Helper function
def _align_distributions(before: str, after: str):
    # 1. Already lists
    if isinstance(before, list) and isinstance(after, list):
        return before, after

    # 2. Already dictionaries
    if isinstance(before, dict) and isinstance(after, dict):
        states = sorted(set(before) | set(after))

        p = [before.get(state, 0) for state in states]
        q = [after.get(state, 0) for state in states]

        return p, q
        
    # 3. JSON
    try:
        p = json.loads(before)
        q = json.loads(after)

        if isinstance(p, dict) and isinstance(q, dict):     
            # Generic state/value distribution, e.g. Qiskit
            
            # Sort all possible states and fill missing entries with 0
            states = sorted(set(p) | set(q))
  
            p = [p.get(state, 0) for state in states]
            q = [q.get(state, 0) for state in states]

            return p, q

        if not isinstance(p, dict) and not isinstance(q, dict):
            return p, q

    except Exception:
        pass

    # 4. Python dict / Counter
    try:
        if before.startswith("Counter(") and before.endswith(")"):
            before = before[len("Counter("):-1]
    
        if after.startswith("Counter(") and after.endswith(")"):
            after = after[len("Counter("):-1]
    
        p = ast.literal_eval(before)
        q = ast.literal_eval(after)
    
        if isinstance(p, dict) and isinstance(q, dict):
            states = sorted(set(p) | set(q))
    
            p = [p.get(state, 0) for state in states]
            q = [q.get(state, 0) for state in states]
    
            return p, q
    
        if isinstance(p, list) and isinstance(q, list):
            return p, q
    
    except Exception:
        pass
        
    return None, None

# Helper function
def _statistical_oracle(seed, results_map: dict[str, tuple[str, str]], func, _align_dist_func, require_equal_length=True):
    if "statistical_observer" in results_map:
        data = results_map["statistical_observer"]
    elif "statistical_sliding_window_observer" in results_map:
        data = results_map["statistical_sliding_window_observer"]
    else:
        raise ValueError("No statistical observer data found")

    inputs = data[0]
    outputs = data[1]
    code_in = seed.read_text(encoding="utf-8")
    output_before = None
    for i in range(len(inputs) - 1, -1, -1):
        if inputs[i] == code_in:
            output_before = outputs[i]
            break
    if output_before is None:
        #print(">>> FAILED (first condition)")
        return 0, 0, 0, 0

    # Newly executed mutant
    output_after = outputs[-1]
    
    # Debug prints - remove later
    # print("INFO: printing types!")
    # print(type(output_before))
    # print(type(output_before[0]))

    #print(type(output_after[0]))
    #print(type(output_after))

    # We will try to parse these input/output and align them 
    p, q = _align_dist_func(output_before, output_after)
    if p is None or q is None:
        #print(">>> FAILED (second condition)")
        return output_before, output_after, -1, 0
    
    # Hopefully, here we are already with the data we need!
    ind_p = isinstance(p, list) and all(isinstance(x, (int, float)) for x in p)
    ind_q = isinstance(q, list) and all(isinstance(x, (int, float)) for x in q)
    if (not ind_p) or (not ind_q):
        print(">>> FAILED (third condition)")
        return output_before, output_after, -1, 0

    if (len(p)==0) or (len(q)==0):
        print(">>> FAILED (fourth condition)")
        return output_before, output_after, -1, 0

    # Make sure all are floats
    p = [float(x) for x in p]
    q = [float(x) for x in q]
    
    if (len(p) == len(q)):
        stat_test_res = func(p, q)
        print (f">>> ORACLE IS USED!!! {func}")  # Debug print - remove later
        return output_before, output_after, stat_test_res, len(p)
    else:
        if (require_equal_length):
            print(">>> FAILED (last condition)")
            return output_before, output_after, -1, len(p) 
        else:
            stat_test_res = func(p, q)
            print (f">>> ORACLE IS USED!!! {func}")  # Debug print - remove later
            return output_before, output_after, stat_test_res, len(p)
#######################################################################################
        
STATISTICAL_CONFIDENCE = float(os.environ.get("STATISTICAL_CONFIDENCE_PARAM", "0.05"))

# chi2_contingency(table) - statistical test
def _chi_square(p: list[float], q: list[float]) -> int:
    if p == q:
        return 0
        
    result = chi2_contingency([p, q])

    conf = STATISTICAL_CONFIDENCE if 0 < STATISTICAL_CONFIDENCE < 1 else 0.01
    return 0 if result.pvalue >= conf else 1

def chi_square_statistical_oracle(seed, results_map: dict[str, tuple[str, str]]):
    return _statistical_oracle(seed, results_map, _chi_square, _align_distributions)


# entropy(p, q) - KL divergence
def _KL(p: list[float], q: list[float]) -> int:
    if p == q:
        return 0
        
    divergence = entropy(p, q)

    conf = STATISTICAL_CONFIDENCE if 0 < STATISTICAL_CONFIDENCE < 1 else 0.01
    return 0 if divergence <= conf else 1

def KL_statistical_oracle(seed, results_map: dict[str, tuple[str, str]]):
    return _statistical_oracle(seed, results_map, _KL, _align_distributions)


# jensenshannon(p, q) - JS distance
def _jensenshannon(p: list[float], q: list[float]) -> int:
    if p == q:
        return 0
        
    distance = jensenshannon(p, q)

    conf = STATISTICAL_CONFIDENCE if 0 < STATISTICAL_CONFIDENCE < 1 else 0.01
    return 0 if distance <= conf else 1

def jensenshannon_statistical_oracle(seed, results_map: dict[str, tuple[str, str]]):
    return _statistical_oracle(seed, results_map, _jensenshannon, _align_distributions)


# The code below is ChatGPT-generated based on the KL_statistical_oracle above (August 12, 2026, 17:17)
#def _chi_square(p, q):
#    result = chisquare(f_obs=q, f_exp=p)
#
#    conf = STATISTICAL_CONFIDENCE if 0 < STATISTICAL_CONFIDENCE < 1 else 0.01
#    return 0 if result.pvalue >= conf else 1
#
#def chi_square_statistical_oracle(seed, results_map: dict[str, tuple[str, str]]):
#    return _statistical_oracle(seed, results_map, _chi_square)
### Removed this as this is not relevant here. But if ever this version is needed, I am happy to add this back.

# This is plain - GPU/ML style oracle, no states from {0,1}^n strings
def _wilcoxon(p: list[float], q: list[float]) -> int:
    if p == q:
        return 0

    result = wilcoxon(p, q)

    conf = STATISTICAL_CONFIDENCE if 0 < STATISTICAL_CONFIDENCE < 1 else 0.01
    return 0 if result.pvalue >= conf else 1

def wilcoxon_statistical_oracle(seed, results_map: dict[str, tuple[str, str]]):
    return _statistical_oracle(seed, results_map, _wilcoxon, _align_distributions_plain)


# This is Qiskit style oracle:
def _KS(p: list[float], q: list[float]) -> int:
    if p == q:
        return 0
        
    p_samples = []
    q_samples = []

    for state, count in enumerate(p):
        p_samples += [state] * int(count)

    for state, count in enumerate(q):
        q_samples += [state] * int(count)

    result = ks_2samp(p_samples, q_samples) # two-sample Kolmogorov–Smirnov test

    conf = STATISTICAL_CONFIDENCE if 0 < STATISTICAL_CONFIDENCE < 1 else 0.01
    return 0 if result.pvalue >= conf else 1

def KS_statistical_oracle(seed, results_map: dict[str, tuple[str, str]]):
    return _statistical_oracle(seed, results_map, _KS, _align_distributions)


# This is plain - GPU/ML style oracle, no states from {0,1}^n strings
def _KS_plain(p: list[float], q: list[float]) -> int:
    if p == q:
        return 0

    result = ks_2samp(p, q)

    conf = STATISTICAL_CONFIDENCE if 0 < STATISTICAL_CONFIDENCE < 1 else 0.01
    return 0 if result.pvalue >= conf else 1

def KS_plain_statistical_oracle(seed, results_map: dict[str, tuple[str, str]]):
    return _statistical_oracle(seed, results_map, _KS_plain, _align_distributions_plain, require_equal_length=False,)


# This is plain - GPU/ML style oracle, no states from {0,1}^n strings
def _anderson_plain(p: list[float], q: list[float]) -> int:
    if p == q:
        return 0

    if len(p) < 2 or len(q) < 2:
        return 0
        
    result = anderson_ksamp([p, q])

    conf = STATISTICAL_CONFIDENCE if 0 < STATISTICAL_CONFIDENCE < 1 else 0.01
    return 0 if result.pvalue >= conf else 1

def anderson_plain_statistical_oracle(seed, results_map: dict[str, tuple[str, str]]):
    return _statistical_oracle(seed, results_map, _anderson_plain, _align_distributions_plain, require_equal_length=False,)
